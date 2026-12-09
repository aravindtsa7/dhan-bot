"""Exact Dhan option lookup, quotes and a manual order ledger."""
import csv
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time
from functools import lru_cache
from io import StringIO
import json
import math
from pathlib import Path
from threading import Lock
import time
from uuid import UUID, uuid4

import pandas as pd
import requests

from paper_feed import IST
from quant_dhan_auth import AUTH_CODES, credentials as read_credentials, token_expiry
from quant_dhan_http import request as dhan_request
from quant_publication import (PublicationError, assert_publication_ready, publication_lock,
                               publish_files, recover_publication)

LAKE = Path(__file__).resolve().parent / 'data_lake'
PAPER_ROOT = LAKE / 'paper_trades'
API = 'https://api.dhan.co/v2'
UNDERLYINGS = {'NIFTY': ('NSE_FNO', 13), 'BANKNIFTY': ('NSE_FNO', 25), 'SENSEX': ('BSE_FNO', 51)}
TERMINAL = {'TRADED', 'REJECTED', 'CANCELLED', 'EXPIRED'}
POSITIONS = 'manual_positions.json'
ORDERS = 'manual_orders.csv'


@dataclass(frozen=True)
class OptionLedger:
    positions: str
    orders: str
    baskets: str
    manual_namespace: str
    basket_namespace: str
    segments: tuple[str, ...]


EQUITY_LEDGER = OptionLedger(POSITIONS, ORDERS, 'ce_pe_baskets.json', 'manual_options',
                            'ce_pe_baskets', ('NSE_FNO', 'BSE_FNO'))

COLUMNS = ('timestamp', 'position_id', 'symbol', 'mode', 'side', 'status', 'order_id',
           'correlation_id', 'filled_qty', 'fill_price', 'realized_pnl', 'method', 'path',
           'http_status', 'request', 'response', 'exit_reason')
AUTO_REASONS = {'TARGET_PROFIT_HIT', 'STOP_LOSS_HIT', 'TRAILING_SL_HIT', 'EOD_EXIT'}
EQUITY_EOD_EXIT_TIME = '15:15'
MCX_EOD_EXIT_TIME = '23:15'
AUTO_RETRY_SECONDS = 5
MAX_AUTO_ATTEMPTS = 3
ENTRY_GRACE_SECONDS = 2.0
_quote_lock = Lock()
_last_quote = -math.inf
_watch_marks = {}
_watch_errors = {}
_next_reconcile = {}
_retry_after = {}


def _today():
    return datetime.now(IST).date().isoformat()


def _price(value):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _integer(value):
    result = _price(value)
    return int(result) if result is not None and result.is_integer() else None


def _master_file(path, lake_root):
    if path is None:
        root = Path(lake_root)
        candidates = (root / 'api-scrip-master.csv', root / 'scrip_master' / 'master.csv',
                      root / 'paper_trades' / 'master.csv')
        path = next((file for file in candidates if file.is_file()), None)
    return Path(path).resolve() if path is not None else None


def _master(path, lake_root):
    path = _master_file(path, lake_root)
    if path is None:
        return ()
    info = path.stat()
    return _read_master(path, info.st_mtime_ns, info.st_size)


@lru_cache(maxsize=4)
def read_scrip_master(path, mtime_ns, size):
    return pd.read_csv(path, dtype=str, keep_default_na=False, encoding='utf-8-sig')


@lru_cache(maxsize=4)
def _read_master(path, mtime_ns, size):
    frame = read_scrip_master(path, mtime_ns, size)
    compact = 'SEM_SMST_SECURITY_ID' in frame
    fields = ('SEM_EXM_EXCH_ID', 'SEM_INSTRUMENT_NAME', 'SEM_SMST_SECURITY_ID', 'SEM_TRADING_SYMBOL',
              'SEM_LOT_UNITS', 'SEM_EXPIRY_DATE', 'SEM_STRIKE_PRICE', 'SEM_OPTION_TYPE') if compact else (
              'EXCH_ID', 'INSTRUMENT', 'SECURITY_ID', 'SYMBOL_NAME', 'LOT_SIZE',
              'SM_EXPIRY_DATE', 'STRIKE_PRICE', 'OPTION_TYPE')
    if not set(fields).issubset(frame):
        raise ValueError('Missing Dhan option fields in the scrip master.')
    names = ('exchange', 'instrument', 'security_id', 'trading_symbol', 'lot_size', 'expiry',
             'strike', 'option_type')
    selected = frame.loc[frame[fields[1]].str.strip().str.upper().eq('OPTIDX'), list(fields)]
    selected.columns = names
    selected = selected.apply(lambda column: column.str.strip())
    symbol_pattern = r'^(NIFTY|BANKNIFTY|SENSEX)(?=$|[ -])'
    underlying = selected.trading_symbol.str.upper().str.extract(symbol_pattern, expand=False)
    if 'SEM_CUSTOM_SYMBOL' in frame:
        custom = frame.loc[selected.index, 'SEM_CUSTOM_SYMBOL'].str.strip().str.upper()
        underlying = underlying.fillna(custom.str.extract(symbol_pattern, expand=False))
    if 'UNDERLYING_SYMBOL' in frame:
        detailed = frame.loc[selected.index, 'UNDERLYING_SYMBOL'].str.strip().str.upper()
        underlying = detailed.where(detailed.ne('') & detailed.ne('NA'), underlying)
    if 'DISPLAY_NAME' in frame:
        display = frame.loc[selected.index, 'DISPLAY_NAME'].str.strip()
        generic = selected.trading_symbol.str.upper().isin([*UNDERLYINGS, 'BSXOPT', ''])
        selected.loc[generic, 'trading_symbol'] = display[generic]
    selected['underlying'] = underlying
    selected = selected[selected.underlying.isin(UNDERLYINGS)].copy()
    selected['expiry'] = pd.to_datetime(selected.expiry, format='mixed', errors='coerce').dt.strftime('%Y-%m-%d')
    records = []
    for row in selected.itertuples(index=False):
        segment = UNDERLYINGS[row.underlying][0]
        sid, lot, strike = _integer(row.security_id), _integer(row.lot_size), _price(row.strike)
        side = row.option_type.upper()
        if (row.exchange.upper() == segment.split('_')[0] and sid and lot and strike and
                isinstance(row.expiry, str) and row.trading_symbol and side in ('CE', 'PE')):
            records.append(dict(underlying=row.underlying, security_id=str(sid),
                                trading_symbol=row.trading_symbol, lot_size=lot, strike=strike,
                                expiry=row.expiry, option_type=side, exchange_segment=segment))
    return tuple(records)


def list_option_expiries(underlying, master_path=None, *, lake_root=LAKE, as_of=None):
    cutoff = str(as_of or _today())
    return sorted({row['expiry'] for row in _master(master_path, lake_root)
                   if row['underlying'] == underlying.upper() and row['expiry'] >= cutoff})


def list_option_strikes(underlying, expiry, option_type, master_path=None, *, lake_root=LAKE):
    return sorted({row['strike'] for row in _master(master_path, lake_root)
                   if (row['underlying'], row['expiry'], row['option_type']) ==
                   (underlying.upper(), str(expiry), option_type.upper())})


def resolve_option_contract(underlying, expiry, strike, option_type, master_path=None, *, lake_root=LAKE):
    key = underlying.upper(), str(expiry), _price(strike), option_type.upper()
    matches = [row for row in _master(master_path, lake_root)
               if (row['underlying'], row['expiry'], row['strike'], row['option_type']) == key]
    if not matches:
        return None
    if any(row != matches[0] for row in matches[1:]):
        raise ValueError('The selected contract is ambiguous in the scrip master.')
    return dict(matches[0])


def _credentials():
    return read_credentials(LAKE.parent / '.env')


def _request(method, path, client, token, payload=None):
    code, body = _request_once(method, path, client, token, payload)
    # Leave all order responses intact for the ledger. A new token is used on
    # the next reconciliation or explicit order attempt.
    if method == 'GET' and _auth_rejected(code, body):
        refreshed = _refresh_token(client, token)
        if refreshed and path == '/positions':
            return _request_once(method, path, client, refreshed, payload)
    return code, body


def _refresh_token(client, token):
    from step6_paper_trader import refresh_access_token
    try:
        return refresh_access_token(client, token)
    except OSError:
        return None


def _auth_rejected(code, body):
    return code == 401 or (code in (200, 400, 403) and
                           str(_broker_details(body)[0]) in AUTH_CODES)


def _request_once(method, path, client, token, payload=None):
    headers = {'access-token': token, 'client-id': client, 'Accept': 'application/json'}
    kwargs = {'json': payload} if payload is not None else {}
    try:
        response = dhan_request(method, API + path, headers=headers, timeout=3, **kwargs)
    except requests.RequestException as exc:
        return None, {'error': type(exc).__name__}
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {'error': 'Non-JSON response'}


def _recent_trade(value, now):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        traded = datetime.fromisoformat(value)
    except ValueError:
        for fmt in ('%d/%m/%Y %H:%M:%S', '%d-%m-%Y %H:%M:%S'):
            try:
                traded = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        else:
            return False
    if traded.tzinfo is None:
        traded = traded.replace(tzinfo=IST)
    return -2 <= (now - traded).total_seconds() <= 30


def fetch_market_ltps(instruments, *, fresh_only=False):
    """Return available quotes, keyed by (Dhan exchange segment, security ID string)."""
    global _last_quote
    payload = {}
    for segment, security_id in dict.fromkeys(instruments):
        payload.setdefault(segment, []).append(int(security_id))
    client, token = _credentials()
    if not payload or not (client and token):
        return {}

    def request(access_token, batch):
        global _last_quote
        with _quote_lock:
            time.sleep(max(0, 1.05 - (time.monotonic() - _last_quote)))
            _last_quote = time.monotonic()
            path = '/marketfeed/quote' if fresh_only else '/marketfeed/ltp'
            return _request('POST', path, client, access_token, batch)

    prices = {}
    for batch in _quote_batches(payload):
        code, body = request(token, batch)
        if _auth_rejected(code, body) or (code == 403 and _broker_details(body) == (None, None)):
            refreshed = _refresh_token(client, token)
            if refreshed:
                token = refreshed
                code, body = request(token, batch)
        if code == 200 and isinstance(body, dict) and isinstance(body.get('data'), dict):
            now = datetime.now(IST)
            for segment, ids in batch.items():
                quotes = body['data'].get(segment)
                if not isinstance(quotes, dict):
                    continue
                for sid in ids:
                    tick = quotes.get(str(sid), quotes.get(sid))
                    price = _price(tick.get('last_price')) if isinstance(tick, dict) else None
                    if price is not None and (not fresh_only or _recent_trade(tick.get('last_trade_time'), now)):
                        prices[segment, str(sid)] = price
    return prices


def _quote_batches(payload):
    instruments = [(segment, sid) for segment, ids in payload.items() for sid in ids]
    for start in range(0, len(instruments), 1000):
        batch = {}
        for segment, sid in instruments[start:start + 1000]:
            batch.setdefault(segment, []).append(sid)
        yield batch


def fetch_option_ltp(security_id, exchange_segment):
    """Return the last traded price, or None when no usable quote is available."""
    key = exchange_segment, str(security_id)
    return fetch_market_ltps([key]).get(key)


def _read_positions(root, ledger=EQUITY_LEDGER):
    path = root / ledger.positions
    try:
        info = path.stat()
        return deepcopy(_position_file(path, info.st_mtime_ns, info.st_size, info.st_ino))
    except FileNotFoundError:
        return []


@lru_cache(maxsize=32)
def _position_file(path, modified, size, inode):
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError('Invalid manual positions ledger.')
    return data


def _read_orders(root, ledger):
    path = root / ledger.orders
    try:
        info = path.stat()
        return _order_file(path, info.st_mtime_ns, info.st_size, info.st_ino)
    except FileNotFoundError:
        return []


@lru_cache(maxsize=16)
def _order_file(path, modified, size, inode):
    with path.open(encoding='utf-8', newline='') as source:
        reader = csv.DictReader(source)
        columns = tuple(reader.fieldnames or ())
        if columns not in (COLUMNS, COLUMNS[:-1]):
            raise ValueError('Invalid manual order history.')
        events = list(reader)
    if columns == COLUMNS[:-1]:
        for event in events:
            event['exit_reason'] = 'MANUAL_EXIT' if event['side'] == 'SELL' else ''
    return events


def _save(root, positions, events, ledger):
    orders = _read_orders(root, ledger)
    stream = StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(orders + events)
    publish_files(root, ledger.manual_namespace, {
        ledger.positions: json.dumps(positions, indent=2, allow_nan=False).encode(),
        ledger.orders: stream.getvalue().encode(),
    }, _locked=True)


def _event(position, side, order, *, method='', path='', code=None, request=None, response=None):
    return dict(timestamp=datetime.now(IST).isoformat(timespec='seconds'), position_id=position['id'],
                symbol=position['trading_symbol'], mode=position['mode'], side=side,
                status=order['status'], order_id=order.get('id'), correlation_id=order.get('correlation_id'),
                filled_qty=order['filled_qty'], fill_price=order.get('fill_price'),
                realized_pnl=position['realized_pnl'] if side == 'SELL' else None,
                exit_reason=(order.get('reason') or 'MANUAL_EXIT') if side == 'SELL' else None,
                method=method, path=path, http_status=code,
                request=json.dumps(request) if request is not None else '',
                response=json.dumps(response) if response is not None else '')


def _snapshot(root, ledger, *, with_orders=True):
    for attempt in range(6):
        try:
            before = assert_publication_ready(root, ledger.manual_namespace)
            positions = _read_positions(root, ledger)
            orders = _read_orders(root, ledger) if with_orders else []
            if before == assert_publication_ready(root, ledger.manual_namespace):
                return positions, orders
        except PublicationError:
            if attempt == 5:
                raise
        time.sleep(.015)
    raise PublicationError('Manual order ledger changed while reading')


def load_manual_positions(root=PAPER_ROOT, *, quotes=None, ledger=EQUITY_LEDGER):
    root = Path(root).resolve()
    positions, _ = _snapshot(root, ledger, with_orders=False)
    acquired, marks = _watch_marks.get((root, ledger), (0, {}))
    if quotes is None:
        quotes = marks if time.monotonic() - acquired <= AUTO_RETRY_SECONDS else {}
    return [_mark(position, quotes) for position in positions]


def load_manual_order_history(root=PAPER_ROOT, *, limit=20, ledger=EQUITY_LEDGER):
    _, events = _snapshot(Path(root), ledger)
    return [dict(row) for row in reversed(events[-limit:])] if limit > 0 else []


def pnl_units(position, quantity):
    return quantity * (position.get('pnl_multiplier', 1) if position['exchange_segment'] == 'MCX_COMM' else 1)


def _mark(position, quotes):
    ltp = _price(quotes.get((position['exchange_segment'], position['security_id'])))
    quantity = position['quantity']
    pnl = None if not quantity or ltp is None else round((ltp - position['entry_price']) * pnl_units(position, quantity), 2)
    return dict(position, current_ltp=ltp, unrealized_pnl=pnl,
                sl_tp_unit=position.get('sl_tp_unit', 'POINTS'),
                target_profit=position.get('target_profit', position.get('target')),
                auto_exit_enabled=position.get('auto_exit_enabled', False))


def _credentials_for_live(confirmed):
    if not confirmed:
        raise ValueError('Confirm Live Real-Money Order before submitting a LIVE order.')
    client, token = _credentials()
    expiry = token_expiry(token)
    if client and (not token or (expiry is not None and expiry <= time.time() + 15)):
        token = _refresh_token(client, token)
    if not (client and token):
        raise ValueError('Dhan client ID and access token are required for LIVE orders.')
    return client, token


def _fill_status(position):
    entry = position['entry_order']
    exit_orders = position['exit_orders']
    bought = entry['filled_qty']
    sold = sum(order['filled_qty'] for order in exit_orders)
    sell_value = sum(order['filled_qty'] * (order.get('fill_price') or 0) for order in exit_orders)
    entry_price = entry.get('fill_price')
    position.update(entry_price=entry_price, exit_price=sell_value / sold if sold else None,
                    quantity=bought - sold,
                    realized_pnl=round(pnl_units(position, sell_value - sold * (entry_price or 0)), 2))
    if bought and 'entered_at_epoch' not in position:
        position['entered_at_epoch'] = time.time()
    if entry['status'] not in TERMINAL:
        position['status'] = 'ENTRY PENDING'
    elif any(order['status'] not in TERMINAL for order in exit_orders):
        position['status'] = 'EXIT PENDING'
    elif position['quantity']:
        position['status'] = 'OPEN'
    else:
        position['status'] = 'CLOSED' if bought else entry['status']
        if position['status'] == 'CLOSED' and exit_orders and exit_orders[-1].get('reason'):
            position['exit_reason'] = exit_orders[-1]['reason']


def _broker_details(body):
    if isinstance(body, dict):
        code = next((body[key] for key in ('errorCode', 'omsErrorCode', 'error_code')
                     if body.get(key) not in (None, '')), None)
        message = next((body[key] for key in ('errorMessage', 'omsErrorDescription', 'error_message')
                        if body.get(key) not in (None, '')), None)
        for key in ('data', 'remarks', 'error'):
            if code is not None and message is not None:
                break
            nested_code, nested_message = _broker_details(body.get(key))
            code = nested_code if code is None else code
            message = nested_message if message is None else message
        return code, message
    return None, None


def record_broker_failure(order, method, path, code, body):
    error_code, message = _broker_details(body)
    status = str(body.get('orderStatus', '')).upper() if isinstance(body, dict) else ''
    failed = str(body.get('status', '')).lower() in ('failed', 'failure', 'error') if isinstance(body, dict) else False
    malformed = (code is not None and 200 <= code < 300 and method in ('POST', 'GET') and
                 path.startswith('/orders') and not status and
                 (method == 'GET' or not isinstance(body, dict) or not body.get('orderId')))
    if (code is not None and 200 <= code < 300 and error_code is None and
            message is None and status not in ('REJECTED', 'FAILED') and not failed and not malformed):
        return
    failure = dict(method=method, path=path, http_status=code, errorCode=error_code, errorMessage=message)
    if message is None:
        failure['detail'] = (body.get('error') if isinstance(body, dict) and isinstance(body.get('error'), str)
                             else None) or ('Dhan response did not identify an order status' if malformed else
                                            'Broker omitted the rejection details' if code is not None else
                                            'No HTTP response from Dhan')
    history = order.setdefault('broker_failures', [])
    if failure not in history:
        # Assign a new list so change detection can compare a shallow snapshot.
        order['broker_failures'] = [*history, failure]
    order.update(http_status=code, errorCode=error_code, errorMessage=message)


def broker_failure_text(order):
    history = order.get('broker_failures')
    if not history:
        return str(order.get('broker_error') or '')
    messages = []
    for failure in history:
        http = f"HTTP {failure['http_status']}" if failure['http_status'] is not None else 'No HTTP response'
        parts = [http, failure.get('errorCode'), failure.get('errorMessage') or failure.get('detail')]
        messages.append(' · '.join(str(part) for part in parts if part not in (None, '')))
    return ' / '.join(dict.fromkeys(messages))


def position_failure_text(position):
    return ' / '.join(dict.fromkeys(detail for order in [position['entry_order'], *position['exit_orders']]
                                    if (detail := broker_failure_text(order))))


def order_event_failure_text(event):
    if not event['response']:
        return ''
    try:
        status = int(event['http_status']) if event['http_status'] else None
        response = json.loads(event['response'])
    except ValueError:
        return ''
    order = {}
    record_broker_failure(order, event['method'], event['path'], status, response)
    return broker_failure_text(order)


def _apply_response(order, code, body):
    if code is None or not isinstance(body, dict):
        return
    if not 200 <= code < 300:
        return
    if body.get('orderId'):
        order['id'] = str(body['orderId'])
    status = str(body.get('orderStatus', '')).upper()
    if status == 'FAILED':
        status = 'REJECTED'
    if not status:
        return
    filled = body.get('filledQty')
    fill_price = _price(body.get('averageTradedPrice'))
    if filled is None and status == 'TRADED':
        filled = order['quantity']
    filled_qty = _integer(filled)
    if filled_qty and fill_price and order['filled_qty'] <= filled_qty <= order['quantity']:
        order.update(filled_qty=filled_qty, fill_price=fill_price)
    if status == 'TRADED' and order['filled_qty'] != order['quantity']:
        return
    if status in TERMINAL - {'TRADED'} and (filled_qty or 0) > order['filled_qty']:
        return
    order['status'] = status


def _filled_order(quantity, price):
    return dict(id='PAPER-' + uuid4().hex[:12], status='TRADED', quantity=quantity,
                filled_qty=quantity, fill_price=price)


def new_live_order(prefix, quantity):
    return dict(correlation_id=prefix + '-' + uuid4().hex[:22], status='UNCONFIRMED',
                 quantity=quantity, filled_qty=0)


def live_order_payload(order, position, side, order_type, price, client):
    return dict(dhanClientId=client, correlationId=order['correlation_id'],
                   transactionType=side, exchangeSegment=position['exchange_segment'],
                   productType=position['product'], orderType=order_type, validity='DAY',
                   securityId=position['security_id'], quantity=order['quantity'], price=price,
                   disclosedQuantity=0, triggerPrice=0, afterMarketOrder=False)


def apply_live_submission(order, code, body):
    record_broker_failure(order, 'POST', '/orders', code, body)
    _apply_response(order, code, body)
    if code is not None and 400 <= code < 500 and code not in (408, 409, 429) and not order.get('id'):
        order['status'] = 'REJECTED'


def live_order_path(order):
    return '/orders/' + (order.get('id') or 'external/' + order['correlation_id'])


def _refresh_order(order, credentials):
    path = live_order_path(order)
    code, body = _request('GET', path, *credentials)
    record_broker_failure(order, 'GET', path, code, body)
    if isinstance(body, dict):
        status = str(body.get('orderStatus')).upper()
        if status in {'CANCELLED', 'EXPIRED'} or (status == 'REJECTED' and order['filled_qty']):
            reported = body.get('filledQty')
            filled = 0 if reported in (0, '0') else _integer(reported)
            if filled is None or not order['filled_qty'] <= filled <= order['quantity']:
                return path, code, body  # Wait for a valid cumulative fill on the terminal order.
    _apply_response(order, code, body)
    return path, code, body


def _submit(root, positions, position, side, quantity, order_type, price, credentials, ledger, *, reason=None):
    client, token = credentials
    order = new_live_order('manual', quantity)
    payload = live_order_payload(order, position, side, order_type, price, client)
    if side == 'BUY':
        position['entry_order'] = order
    else:
        order.update(reason=reason, submitted_at=time.time())
        position['exit_orders'].append(order)
        position.pop('pending_entry_exit', None)
    _fill_status(position)
    _save(root, positions, [_event(position, side, order, method='POST', path='/orders', request=payload)], ledger)
    code, body = _request('POST', '/orders', client, token, payload)
    apply_live_submission(order, code, body)
    _fill_status(position)
    _save(root, positions, [_event(position, side, order, method='POST', path='/orders', code=code, response=body)], ledger)
    if _auth_rejected(code, body):
        _refresh_token(client, token)
    return dict(position)


def _threshold(value, label):
    if value in (None, 0):
        return None
    if (price := _price(value)) is None:
        raise ValueError(f'{label} must be zero or positive.')
    return price


def place_manual_option_order(contract, lots=1, *, mode='PAPER', order_type='MARKET', limit_price=None,
                              product='INTRADAY', stop_loss=None, target=None, target_profit=None,
                              sl_tp_unit=None, include_charges_buffer=False, trailing_breakeven_trigger=None,
                              auto_exit_enabled=None, ltp=None, live_confirmed=False, root=PAPER_ROOT,
                              ledger=EQUITY_LEDGER, intent_id=None):
    lots = _integer(lots)
    lot_size = _integer(contract['lot_size'])
    sid = _integer(contract['security_id'])
    if not (lots and lot_size and sid):
        raise ValueError('Lots, lot size and security ID must be positive integers.')
    if (mode not in ('PAPER', 'LIVE') or order_type not in ('MARKET', 'LIMIT') or
            product not in ('INTRADAY', 'MARGIN') or contract['option_type'] not in ('CE', 'PE') or
            contract['exchange_segment'] not in ledger.segments):
        raise ValueError('Invalid manual trading parameters.')
    if contract['exchange_segment'] == 'MCX_COMM' and not _price(contract.get('pnl_multiplier')):
        raise ValueError('A verified MCX premium multiplier is required for this contract.')
    expiry = date.fromisoformat(str(contract['expiry'])).isoformat()
    if expiry < _today():
        raise ValueError('The option contract has expired.')
    price = _price(limit_price) if order_type == 'LIMIT' else 0
    if price is None:
        raise ValueError('Enter a positive limit price.')
    credentials = _credentials_for_live(live_confirmed) if mode == 'LIVE' else None
    legacy_target = target is not None and target_profit is None and sl_tp_unit is None
    unit = str(sl_tp_unit).upper() if sl_tp_unit is not None else ('POINTS' if legacy_target else 'INR')
    if unit not in ('INR', 'POINTS'):
        raise ValueError('Target and stop-loss unit must be INR or POINTS.')
    profit = _threshold(target_profit if target_profit is not None else target, 'Target profit')
    stop = _threshold(stop_loss, 'Stop loss')
    trigger = _threshold(trailing_breakeven_trigger, 'Trailing breakeven trigger')
    automatic = (not legacy_target if auto_exit_enabled is None else bool(auto_exit_enabled))
    automatic = automatic and any(rule is not None for rule in (profit, stop, trigger))
    quantity = lot_size * lots
    position_id = UUID(str(intent_id)).hex if intent_id is not None else uuid4().hex
    position = dict(contract, id=position_id, security_id=str(sid), lot_size=lot_size, mode=mode,
                    product=product, lots=lots, side='BUY', exit_orders=[],
                    sl_tp_unit=unit, target_profit=profit, stop_loss=stop,
                    trailing_breakeven_trigger=trigger, trailing_breakeven_armed=False,
                    include_charges_buffer=bool(include_charges_buffer) and unit == 'INR',
                    auto_exit_enabled=automatic,
                    live_auto_exit_authorized=automatic and mode == 'LIVE',
                    eod_exit_enabled=product == 'INTRADAY',
                    created_at=datetime.fromtimestamp(time.time(), IST).isoformat(timespec='seconds'))
    if target is not None:
        position['target'] = profit
    if mode == 'LIVE':
        position['client_id'] = credentials[0]
    else:
        quote = _price(ltp)
        if quote is None:
            quote = _price(fetch_option_ltp(sid, contract['exchange_segment']))
        if quote is None:
            raise ValueError('LTP is unavailable. Refresh the quote before placing a PAPER order.')
        if order_type == 'LIMIT' and price < quote:
            raise ValueError(f'PAPER buy limit {price:g} is below the current LTP {quote:g}.')
        position['entry_order'] = _filled_order(quantity, quote)
    root = Path(root)
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        if intent_id is not None:
            existing = next((p for p in positions if p['id'] == position_id), None)
            if existing is not None:
                if existing['mode'] != mode or existing.get('client_id') != position.get('client_id'):
                    raise ValueError('This order intent belongs to a different trading session.')
                return existing
        if mode == 'LIVE' and any(
                p.get('client_id') == credentials[0] and p['security_id'] == str(sid)
                and p['exchange_segment'] == contract['exchange_segment'] and p['product'] == product
                and p['entry_order']['status'] not in TERMINAL for p in positions):
            raise ValueError('Refresh the unresolved LIVE buy for this contract before submitting another.')
        if mode == 'LIVE':
            from quant_ce_pe_basket import _read as read_baskets
            if any(item.get('client_id') == credentials[0] and
                   any(_position_key(leg) == _position_key(position) and
                       leg['entry_order']['status'] not in TERMINAL for leg in item['legs'].values())
                   for item in read_baskets(root, ledger)):
                raise ValueError('An unresolved LIVE basket buy uses this contract and product.')
        positions.append(position)
        if mode == 'LIVE':
            return _submit(root, positions, position, 'BUY', quantity, order_type, price, credentials, ledger)
        _fill_status(position)
        _save(root, positions, [_event(position, 'BUY', position['entry_order'])], ledger)
        return _mark(position, {(position['exchange_segment'], str(sid)): quote})


def _position_key(row):
    return row['security_id'], row['exchange_segment'], row['product']


def _broker_net_quantity(rows, position):
    key = _position_key(position)
    try:
        return sum(int(str(row['netQty'])) for row in rows if
                   (str(row.get('securityId')), row.get('exchangeSegment'), row.get('productType')) == key)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Dhan returned an invalid net quantity for {position['trading_symbol']}.") from exc


def _broker_positions(credentials):
    code, rows = _request('GET', '/positions', *credentials)
    if code != 200 or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Unable to verify the open quantity at Dhan.')
    return rows


def _check_broker_quantity(root, position, positions, credentials, ledger):
    client = credentials[0]
    available = _broker_net_quantity(_broker_positions(credentials), position)
    key = _position_key(position)
    tracked = sum(p['quantity'] for p in positions if p.get('client_id') == client and _position_key(p) == key)
    from quant_ce_pe_basket import _read as read_baskets
    tracked += sum(leg['quantity'] for basket in read_baskets(root, ledger) if basket.get('client_id') == client
                   for leg in basket['legs'].values() if _position_key(leg) == key)
    if available < tracked:
        raise ValueError('Dhan reports insufficient open quantity for this manual exit.')


def _can_exit(position):
    return position['status'] == 'OPEN' or (position['mode'] == 'LIVE' and position['status'] == 'ENTRY PENDING'
                                          and position['quantity'] > 0)


def _needs_eod_exit(position, now):
    if position.get('product') != 'INTRADAY' or not position.get(
            'eod_exit_enabled', position.get('live_auto_exit_authorized', False)):
        return False
    if not (_can_exit(position) or (position['mode'] == 'LIVE' and position['status'] == 'ENTRY PENDING')):
        return False
    cutoff = MCX_EOD_EXIT_TIME if position['exchange_segment'] == 'MCX_COMM' else EQUITY_EOD_EXIT_TIME
    opened = datetime.fromisoformat(position['created_at'])
    opened = opened.astimezone(IST) if opened.tzinfo is not None else opened.replace(tzinfo=IST)
    return now >= datetime.combine(opened.date(), clock_time.fromisoformat(cutoff), tzinfo=IST).timestamp()


def _cancel_entry_remainder(root, positions, position, credentials, ledger, reason):
    entry = position['entry_order']
    now = time.time()
    if not position.get('pending_entry_exit'):
        position['pending_entry_exit'] = reason
        _save(root, positions, [], ledger)
    if entry.get('id') and now - entry.get('cancel_attempted_at', 0) >= AUTO_RETRY_SECONDS:
        entry['cancel_attempted_at'] = now
        _save(root, positions, [], ledger)
        path = live_order_path(entry)
        code, body = _request('DELETE', path, *credentials)
        record_broker_failure(entry, 'DELETE', path, code, body)
        event = _event(position, 'BUY', entry, method='DELETE', path=path, code=code, response=body)
        path, code, body = _refresh_order(entry, credentials)
        _fill_status(position)
        _save(root, positions, [event, _event(position, 'BUY', entry, method='GET', path=path,
                                             code=code, response=body)], ledger)
    return entry['status'] in TERMINAL


def exit_manual_position(position_id, *, ltp=None, live_confirmed=False, reason='MANUAL_EXIT', root=PAPER_ROOT,
                         ledger=EQUITY_LEDGER, _resume_entry_exit=False):
    root = Path(root)
    if reason not in AUTO_REASONS | {'MANUAL_EXIT'}:
        raise ValueError('Unknown manual exit reason.')
    automated = reason in AUTO_REASONS
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        position = next((p for p in positions if p['id'] == position_id), None)
        if not position or not (_can_exit(position) or (reason == 'EOD_EXIT' and _needs_eod_exit(position, time.time()))):
            raise ValueError('This manual position is no longer open for exit.')
        if _resume_entry_exit and position.get('pending_entry_exit') != reason:
            raise ValueError('The saved partial-entry exit is no longer pending.')
        if automated and (position.get('auto_exit_reason') != reason or
                          (reason != 'EOD_EXIT' and not position.get('auto_exit_enabled'))):
            raise ValueError('The position has no matching automatic exit signal.')
        if position['mode'] == 'LIVE':
            if automated and not _auto_retry_ready(position, time.time()):
                raise ValueError('An automatic square-off attempt is pending a retry.')
            if reason == 'EOD_EXIT':
                consent = _needs_eod_exit(position, time.time())
            else:
                consent = position.get('live_auto_exit_authorized', False) if automated else live_confirmed
            credentials = _credentials_for_live(consent)
            if credentials[0] != position['client_id']:
                raise ValueError('This LIVE position belongs to a different Dhan client ID.')
            if position['entry_order']['status'] not in TERMINAL and not _cancel_entry_remainder(
                    root, positions, position, credentials, ledger, reason):
                return dict(position)
            if not position['quantity']:
                return dict(position)
            _check_broker_quantity(root, position, positions, credentials, ledger)
            return _submit(root, positions, position, 'SELL', position['quantity'], 'MARKET', 0,
                           credentials, ledger, reason=reason)
        price = _price(ltp) or fetch_option_ltp(position['security_id'], position['exchange_segment'])
        if price is None:
            raise ValueError('LTP is unavailable for this PAPER exit.')
        order = _filled_order(position['quantity'], price)
        order['reason'] = reason
        position['exit_orders'].append(order)
        _fill_status(position)
        _save(root, positions, [_event(position, 'SELL', order)], ledger)
        return dict(position)


def exit_all_manual_positions(*, quotes=None, live_confirmed=False, root=PAPER_ROOT, ledger=EQUITY_LEDGER):
    positions = [p for p in load_manual_positions(root, quotes=quotes, ledger=ledger) if _can_exit(p)]
    if any(p['mode'] == 'LIVE' for p in positions) and not live_confirmed:
        raise ValueError('Confirm Live Real-Money Order to exit all manual positions.')
    results = []
    for position in positions:
        try:
            result = exit_manual_position(position['id'], ltp=position['current_ltp'],
                                          live_confirmed=live_confirmed, root=root, ledger=ledger)
        except (OSError, ValueError) as exc:
            result = dict(position, error=str(exc))
        results.append(result)
    return results


def refresh_manual_orders(root=PAPER_ROOT, *, auto_only=False, ledger=EQUITY_LEDGER):
    """Reconcile in-flight LIVE orders, including submissions with unknown outcomes."""
    root = Path(root)
    positions = load_manual_positions(root, ledger=ledger)
    if not any(_pending_order_check(p, auto_only) for p in positions):
        return
    client, token = _credentials()
    if not (client and token):
        raise ValueError('Dhan credentials are required to refresh LIVE order status.')
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        events = []
        for position in positions:
            if position.get('client_id') != client or not _pending_order_check(position, auto_only):
                continue
            orders = [('BUY', position['entry_order'])] + [('SELL', order) for order in position['exit_orders']]
            for side, order in orders:
                if order['status'] in TERMINAL:
                    continue
                before = dict(order)
                path, code, body = _refresh_order(order, (client, token))
                _fill_status(position)
                if not auto_only or order != before:
                    events.append(_event(position, side, order, method='GET', path=path, code=code, response=body))
        if events:
            _save(root, positions, events, ledger)


def _pending_order_check(position, auto_only):
    return position['mode'] == 'LIVE' and position['status'] in ('ENTRY PENDING', 'EXIT PENDING')


_UNCHANGED = object()


def update_manual_position_targets(position_id, *, target_profit=_UNCHANGED, stop_loss=_UNCHANGED, root=PAPER_ROOT,
                                   ledger=EQUITY_LEDGER):
    """Edit target and stop in the saved unit. Zero or None clears that threshold."""
    root = Path(root)
    changes = {key: _threshold(value, label) for key, value, label in (
        ('target_profit', target_profit, 'Target profit'), ('stop_loss', stop_loss, 'Stop loss'))
        if value is not _UNCHANGED}
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        position = next((p for p in positions if p['id'] == position_id), None)
        if not position or not _can_exit(position) or position.get('auto_exit_reason') or position.get('pending_entry_exit'):
            raise ValueError('Targets can only be edited on an open position before square-off starts.')
        if changes:
            position.update(changes)
            if 'target' in position and 'target_profit' in changes:
                position['target'] = changes['target_profit']
            _save(root, positions, [], ledger)
        return dict(position)


@lru_cache(maxsize=3)
def option_fee_config(underlying):
    # BANKNIFTY and NIFTY both use NSE option charges.
    from quant_backtester import Config
    return Config(instrument='SENSEX' if underlying == 'SENSEX' else 'NIFTY')


def estimate_option_charges(position, entry, exit_price, quantity, day, *, extra_exits=0):
    if position['exchange_segment'] == 'MCX_COMM':
        from quant_mcx_options import estimate_mcx_option_charges
        return estimate_mcx_option_charges(position, entry, exit_price, quantity, extra_exits=extra_exits)
    from quant_backtester import fees
    config = option_fee_config(position.get('underlying'))
    total = fees(config, entry, exit_price, quantity, day)['total_cost']
    return total + extra_exits * config.brokerage * (1 + config.gst_rate)


def in_entry_grace(position, now):
    entered = position.get('entered_at_epoch')
    return entered is not None and 0 <= now - entered < ENTRY_GRACE_SECONDS


def _risk_signal(position, ltp, now):
    entry = position['entry_price']
    points = round(ltp - entry, 8)
    quantity = position['quantity']
    inr = position['sl_tp_unit'] == 'INR'
    gross = round(pnl_units(position, points * quantity), 2) if inr else points
    target = position.get('target_profit')
    stop = position.get('stop_loss')
    trigger = position.get('trailing_breakeven_trigger')
    if target is not None and gross >= target:
        charges = (estimate_option_charges(position, entry, ltp, quantity, _today())
                   if inr and position.get('include_charges_buffer') else 0.0)
        if round(gross - charges, 2 if inr else 8) >= target:
            return 'TARGET_PROFIT_HIT'
    if position.get('trailing_breakeven_armed'):
        return 'TRAILING_SL_HIT' if gross <= 0 else None
    if stop is not None and gross <= -stop and not (ltp == entry and in_entry_grace(position, now)):
        return 'STOP_LOSS_HIT'
    if trigger is not None and gross >= trigger:
        position['trailing_breakeven_armed'] = True
    return None


def _is_watched(position):
    return (_can_exit(position) and position.get('auto_exit_enabled') and
            position['expiry'] >= _today() and
            (position.get('auto_exit_reason') or any(position.get(key) for key in
                                                    ('target_profit', 'stop_loss', 'trailing_breakeven_trigger'))))


def manual_watch_instruments(root=PAPER_ROOT, *, ledger=EQUITY_LEDGER):
    return {(p['exchange_segment'], p['security_id']) for p in load_manual_positions(root, ledger=ledger) if _is_watched(p)}


def manual_watch_error(position_id, root=PAPER_ROOT):
    return _watch_errors.get((Path(root).resolve(), position_id))


def _auto_attempts(position):
    return [order for order in position['exit_orders'] if order.get('reason') in AUTO_REASONS]


def _auto_retry_ready(position, now):
    attempts = _auto_attempts(position)
    return len(attempts) < MAX_AUTO_ATTEMPTS and (
        not attempts or now - attempts[-1].get('submitted_at', 0) >= AUTO_RETRY_SECONDS)


def _auto_exit_signals(root, quotes, ledger):
    signals = []
    now = time.time()
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        changed = False
        for position in positions:
            key = root, position['id']
            if reason := position.get('pending_entry_exit'):
                if (_can_exit(position) or _needs_eod_exit(position, now)) and time.monotonic() >= _retry_after.get(key, 0):
                    signals.append((position['id'], None, reason, True))
                continue
            eod_due = _needs_eod_exit(position, now)
            if not (_is_watched(position) or eod_due):
                continue
            ltp = _price(quotes.get((position['exchange_segment'], position['security_id'])))
            reason = position.get('auto_exit_reason')
            if not reason and eod_due:
                reason = position['auto_exit_reason'] = 'EOD_EXIT'
                changed = True
            elif not reason and ltp is not None:
                armed = position.get('trailing_breakeven_armed')
                reason = _risk_signal(position, ltp, now)
                if reason:
                    position['auto_exit_reason'] = reason
                changed |= bool(reason) or armed != position.get('trailing_breakeven_armed')
            if not reason or (ltp is None and position['mode'] == 'PAPER'):
                continue
            if len(_auto_attempts(position)) >= MAX_AUTO_ATTEMPTS:
                _watch_errors[key] = 'Automatic square-off needs attention after repeated broker attempts.'
            elif _auto_retry_ready(position, now) and time.monotonic() >= _retry_after.get(key, 0):
                signals.append((position['id'], ltp, reason, False))
        if changed:
            _save(root, positions, [], ledger)
    return signals


def evaluate_and_manage_manual_positions(root=PAPER_ROOT, *, quotes=None, ledger=EQUITY_LEDGER):
    """Batch-mark watched positions, persist risk signals and reconcile actual LIVE fills."""
    root = Path(root).resolve()
    book = root, ledger
    try:
        positions = load_manual_positions(root, ledger=ledger)
    except PublicationError:
        # A server can die during a multi-file commit. Recovery belongs to the
        # watcher/writer, so navigation can remain read-only and bounded.
        recover_publication(root, ledger.manual_namespace)
        positions = load_manual_positions(root, ledger=ledger)
    if not positions:
        return []
    pending = [p for p in positions if _pending_order_check(p, True)]
    if not pending:
        _next_reconcile.pop(book, None)
    elif time.monotonic() >= _next_reconcile.get(book, 0):
        _next_reconcile[book] = time.monotonic() + AUTO_RETRY_SECONDS
        try:
            refresh_manual_orders(root, auto_only=True, ledger=ledger)
        except (OSError, ValueError) as exc:
            for position in pending:
                _watch_errors[root, position['id']] = str(exc)
        else:
            for position in pending:
                _watch_errors.pop((root, position['id']), None)
        positions = load_manual_positions(root, ledger=ledger)
    now = time.time()
    due = [p for p in positions if _needs_eod_exit(p, now)]
    keys = {(p['exchange_segment'], p['security_id']) for p in positions
            if _is_watched(p) or (p['mode'] == 'PAPER' and p in due)}
    if not keys and not due and not any(p.get('pending_entry_exit') for p in positions):
        _watch_marks.pop(book, None)
        return positions
    if quotes is None:
        fresh = any(p['mode'] == 'LIVE' and _is_watched(p) for p in positions)
        quotes = (fetch_market_ltps(keys, fresh_only=True) if fresh else fetch_market_ltps(keys)) if keys else {}
    _watch_marks[book] = (time.monotonic(), quotes)
    for position_id, ltp, reason, resume in _auto_exit_signals(root, quotes, ledger):
        key = root, position_id
        try:
            result = exit_manual_position(position_id, ltp=ltp, reason=reason, root=root, ledger=ledger,
                                          live_confirmed=resume and reason == 'MANUAL_EXIT', _resume_entry_exit=resume)
            if result.get('pending_entry_exit'):
                _watch_errors[key] = 'Waiting for Dhan to confirm cancellation and the final entry fill quantity.'
                _retry_after[key] = time.monotonic() + AUTO_RETRY_SECONDS
            elif result['status'] == 'OPEN' and reason in AUTO_REASONS:
                _watch_errors[key] = 'Dhan did not close the full quantity. The watcher will retry.'
            else:
                _watch_errors.pop(key, None)
                _retry_after.pop(key, None)
        except (OSError, ValueError) as exc:
            _watch_errors[key] = str(exc)
            _retry_after[key] = time.monotonic() + AUTO_RETRY_SECONDS
    return load_manual_positions(root, quotes=quotes, ledger=ledger)


def start_manual_monitor(root=PAPER_ROOT, *, interval=1.0):
    """Start the shared server watcher for this paper-trades directory."""
    from quant_ce_pe_basket import start_basket_monitor
    return start_basket_monitor(root, interval=interval)
