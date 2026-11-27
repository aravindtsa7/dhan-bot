"""Commodity option contracts and MCX execution ledgers."""
from functools import lru_cache
import math
from threading import Lock
import time

import pandas as pd

import quant_ce_pe_basket as basket
import quant_manual_options as manual

SEGMENT = 'MCX_COMM'
MCX_LEDGER = manual.OptionLedger('mcx_manual_positions.json', 'mcx_manual_orders.csv',
                                'mcx_ce_pe_baskets.json', 'mcx_manual_options',
                                'mcx_ce_pe_baskets', (SEGMENT,))
POPULAR = ('CRUDEOIL', 'CRUDEOILM', 'NATURALGAS', 'NATGASMINI', 'GOLD', 'GOLDM', 'SILVER', 'SILVERM')
# Dhan's MCX order quantity is in contracts. These are the exchange premium
# quotation units per contract, e.g. GOLD is 1 kg quoted per 10 grams.
PREMIUM_MULTIPLIERS = {
    'CRUDEOIL': 100, 'CRUDEOILM': 10, 'NATURALGAS': 1250, 'NATGASMINI': 250,
    'GOLD': 100, 'GOLDM': 10, 'SILVER': 30, 'SILVERM': 5, 'COPPER': 2500, 'ZINC': 5000,
}
ALIASES = {'NATURALGASM': 'NATGASMINI', 'NATURALGASMINI': 'NATGASMINI'}
BROKERAGE_PER_ORDER = 20.0
QUOTE_CACHE_SECONDS = 1.0
_quote_lock = Lock()
_quote_cache = {False: {}, True: {}}
_last_ltps = {}


def estimate_mcx_option_charges(contract, entry, exit_price, quantity, *, extra_exits=0):
    """Estimate a premium round trip. Contract count scales turnover-based charges."""
    units = manual.pnl_units(contract, quantity)
    buy, sell = entry * units, exit_price * units
    turnover = buy + sell
    brokerage = (2 + extra_exits) * BROKERAGE_PER_ORDER
    # MCX F&A/631/2024 on premium turnover, CTT on sale, stamp duty on purchase.
    exchange = round(turnover * .000418, 2)
    sebi = round(turnover * .000001, 2)
    gst = round((brokerage + exchange + sebi) * .18, 2)
    ctt = math.floor(sell * .0005 + .5)
    stamp = math.floor(buy * .00003 + .5)
    return round(brokerage + exchange + sebi + gst + ctt + stamp, 2)


def _underlying(value):
    symbol = value.strip().upper()
    return ALIASES.get(symbol, symbol)


@lru_cache(maxsize=4)
def _read_mcx_master(path, mtime_ns, size):
    source = pd.read_csv(path, dtype=str, keep_default_na=False, encoding='utf-8-sig')
    compact = 'SEM_SMST_SECURITY_ID' in source
    fields = ('SEM_EXM_EXCH_ID', 'SEM_INSTRUMENT_NAME', 'SEM_SMST_SECURITY_ID', 'SEM_TRADING_SYMBOL',
              'SEM_LOT_UNITS', 'SEM_EXPIRY_DATE', 'SEM_STRIKE_PRICE', 'SEM_OPTION_TYPE') if compact else (
              'EXCH_ID', 'INSTRUMENT', 'SECURITY_ID', 'SYMBOL_NAME', 'LOT_SIZE',
              'SM_EXPIRY_DATE', 'STRIKE_PRICE', 'OPTION_TYPE')
    if not set(fields).issubset(source):
        raise ValueError('Missing MCX option fields in the Dhan scrip master.')
    frame = source.loc[source[fields[0]].str.strip().str.upper().eq('MCX') &
                       source[fields[1]].str.strip().str.upper().eq('OPTFUT'), list(fields[2:])]
    frame.columns = ('security_id', 'trading_symbol', 'lot_size', 'expiry', 'strike', 'option_type')
    frame = frame.apply(lambda column: column.str.strip())
    prefix = frame.trading_symbol.str.extract(r'^([A-Za-z0-9]+)(?=$|[ -])', expand=False)
    underlying_col = 'SM_SYMBOL_NAME' if compact else 'UNDERLYING_SYMBOL'
    if underlying_col in source:
        names = source.loc[frame.index, underlying_col].str.strip().str.upper()
        prefix = names.where(names.str.fullmatch(r'[A-Z0-9]+') & ~names.isin(('NA', 'NULL')), prefix)
    frame['underlying'] = prefix.fillna('').map(_underlying)
    if 'DISPLAY_NAME' in source:
        generic = frame.trading_symbol.str.upper().eq(frame['underlying']) | frame.trading_symbol.eq('')
        frame.loc[generic, 'trading_symbol'] = source.loc[frame.index[generic], 'DISPLAY_NAME'].str.strip()
    frame['expiry'] = pd.to_datetime(frame.expiry, format='mixed', errors='coerce').dt.strftime('%Y-%m-%d')
    multiplier_col = next((column for column in ('PNL_MULTIPLIER', 'PRICE_MULTIPLIER', 'MULTIPLIER')
                           if column in source), None)
    frame['multiplier'] = source.loc[frame.index, multiplier_col] if multiplier_col else None
    contracts = []
    for row in frame.itertuples(index=False):
        sid, lot = manual._integer(row.security_id), manual._integer(row.lot_size)
        strike, side = manual._price(row.strike), row.option_type.upper()
        if not (row.underlying and sid and lot and strike and row.trading_symbol and
                isinstance(row.expiry, str) and side in ('CE', 'PE')):
            continue
        multiplier = manual._price(row.multiplier) or PREMIUM_MULTIPLIERS.get(row.underlying)
        contracts.append(dict(underlying=row.underlying, security_id=str(sid), trading_symbol=row.trading_symbol,
                              lot_size=lot, pnl_multiplier=multiplier, exchange_segment=SEGMENT,
                              strike=strike, option_type=side, expiry=row.expiry))
    return tuple(contracts)


def _contracts(master_path, lake_root):
    path = manual._master_file(master_path, lake_root)
    if path is None:
        return ()
    info = path.stat()
    return _read_mcx_master(path, info.st_mtime_ns, info.st_size)


def list_mcx_underlyings(master_path=None, *, lake_root=manual.LAKE, as_of=None):
    cutoff = str(as_of or manual._today())
    names = {row['underlying'] for row in _contracts(master_path, lake_root) if row['expiry'] >= cutoff}
    return [name for name in POPULAR if name in names] + sorted(names.difference(POPULAR))


def list_mcx_expiries(underlying, master_path=None, *, lake_root=manual.LAKE, as_of=None):
    cutoff = str(as_of or manual._today())
    name = _underlying(underlying)
    return sorted({row['expiry'] for row in _contracts(master_path, lake_root)
                   if row['underlying'] == name and row['expiry'] >= cutoff})


def list_mcx_strikes(underlying, expiry, option_type, master_path=None, *, lake_root=manual.LAKE):
    key = _underlying(underlying), str(expiry), option_type.upper()
    return sorted({row['strike'] for row in _contracts(master_path, lake_root)
                   if (row['underlying'], row['expiry'], row['option_type']) == key})


def resolve_mcx_option_contract(underlying, expiry, strike, option_type, master_path=None, *, lake_root=manual.LAKE):
    key = _underlying(underlying), str(expiry), manual._price(strike), option_type.upper()
    matches = [row for row in _contracts(master_path, lake_root)
               if (row['underlying'], row['expiry'], row['strike'], row['option_type']) == key]
    if not matches:
        return None
    if any(row != matches[0] for row in matches[1:]):
        raise ValueError('The selected MCX contract is ambiguous in the Dhan scrip master.')
    return dict(matches[0])


def fetch_mcx_market_ltps(instruments, *, fresh_only=False):
    """Share one-second quote results across the watcher and Streamlit sessions."""
    instruments = set(instruments)
    if not instruments:
        return {}
    with _quote_lock:
        cache = _quote_cache[fresh_only]
        now = time.monotonic()
        missing = {key for key in instruments if now - cache.get(key, (-math.inf, None))[0] >= QUOTE_CACHE_SECONDS}
        if missing:
            prices = (manual.fetch_market_ltps(missing, fresh_only=True) if fresh_only else
                      manual.fetch_market_ltps(missing))
            cache.update({key: (now, prices.get(key)) for key in missing})
            if fresh_only:
                _quote_cache[False].update({key: (now, price) for key, price in prices.items()})
            _last_ltps.update({key: price for key, price in prices.items() if key[0] == SEGMENT})
        return {key: cache[key][1] for key in instruments if cache[key][1] is not None}


def fetch_mcx_option_ltp(security_id, *, fresh_only=False):
    """Fetch one LTP or a mapping keyed by (segment, ID) for a batch of IDs."""
    if isinstance(security_id, (int, str)):
        key = SEGMENT, str(security_id)
        return fetch_mcx_market_ltps({key}, fresh_only=fresh_only).get(key)
    return fetch_mcx_market_ltps({(SEGMENT, str(sid)) for sid in security_id}, fresh_only=fresh_only)


def mcx_open_quote_keys(positions, baskets):
    keys = {(SEGMENT, position['security_id']) for position in positions if position['status'] == 'OPEN'}
    keys.update((SEGMENT, leg['security_id']) for item in baskets if item['status'] not in basket.DONE
                for leg in item['legs'].values() if leg['quantity'])
    return keys


def _display_quotes(quotes):
    if quotes is None:
        return None
    # Keep the last good quote through a feed outage for display only.
    with _quote_lock:
        return _last_ltps | quotes


def place_mcx_manual_order(contract, lots=1, **kwargs):
    return manual.place_manual_option_order(contract, lots, ledger=MCX_LEDGER, **kwargs)


def exit_mcx_manual_position(position_id, **kwargs):
    return manual.exit_manual_position(position_id, ledger=MCX_LEDGER, **kwargs)


def exit_all_mcx_manual_positions(**kwargs):
    return manual.exit_all_manual_positions(ledger=MCX_LEDGER, **kwargs)


def update_mcx_manual_targets(position_id, **kwargs):
    return manual.update_manual_position_targets(position_id, ledger=MCX_LEDGER, **kwargs)


def load_mcx_manual_positions(root=manual.PAPER_ROOT, *, quotes=None):
    return manual.load_manual_positions(root, ledger=MCX_LEDGER, quotes=_display_quotes(quotes))


def load_mcx_manual_orders(root=manual.PAPER_ROOT):
    return manual.load_manual_order_history(root, ledger=MCX_LEDGER)


def evaluate_and_manage_mcx_manual(root=manual.PAPER_ROOT, *, quotes=None):
    return manual.evaluate_and_manage_manual_positions(root, quotes=quotes, ledger=MCX_LEDGER)


def enter_mcx_ce_pe_basket(underlying, expiry, ce_strike, pe_strike, lots=1, **kwargs):
    return basket.enter_ce_pe_basket(_underlying(underlying), expiry, ce_strike, pe_strike, lots,
                                     ledger=MCX_LEDGER, resolve_contract=resolve_mcx_option_contract, **kwargs)


def close_mcx_basket(basket_id, reason='MANUAL_EXIT', **kwargs):
    return basket.close_basket(basket_id, reason, ledger=MCX_LEDGER, **kwargs)


def load_mcx_baskets(root=manual.PAPER_ROOT, *, quotes=None):
    return basket.load_baskets(root, ledger=MCX_LEDGER, quotes=_display_quotes(quotes))


def evaluate_and_manage_mcx_baskets(root=manual.PAPER_ROOT, *, quotes=None):
    return basket.evaluate_and_manage_baskets(root, quotes=quotes, ledger=MCX_LEDGER)
