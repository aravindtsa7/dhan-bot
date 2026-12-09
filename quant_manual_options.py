"""Exact Dhan option lookup, quotes and a manual order ledger."""
import csv
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time
from functools import lru_cache
from io import StringIO
import json
import math
import os
from pathlib import Path
from threading import Lock
import time
from uuid import UUID, uuid4

import pandas as pd
import requests

from paper_feed import IST
from quant_dhan_auth import AUTH_CODES, credentials as read_credentials, token_expiry
from quant_dhan_http import request as dhan_request
from quant_publication import (PublicationError, _json, assert_publication_ready, publication_lock,
                               publish_files, recover_publication, serialized_file_lock)
from quant_worker_state import (WATCHER_MAX_AGE, account_tag, is_fresh, read_worker_health,
                                worker_marks)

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
# MCX 2026 trading holidays, with morning and evening applicability.
_MCX_CLOSED_2026 = {'2026-01-26', '2026-04-03', '2026-10-02', '2026-12-25'}
_MCX_AM_CLOSED_2026 = {'2026-03-03', '2026-03-26', '2026-03-31', '2026-04-14', '2026-05-01',
                       '2026-05-28', '2026-06-26', '2026-09-14', '2026-10-20', '2026-11-10', '2026-11-24'}
_MCX_PM_CLOSED_2026 = {'2026-01-01'}
AUTO_RETRY_SECONDS = 5
MAX_AUTO_ATTEMPTS = 3
EXIT_PENDING_TIMEOUT = 30
EXIT_RECONCILIATION_TIMEOUT = 60
OPEN_EXIT_STATUSES = {'PENDING', 'PART_TRADED', 'PARTIALLY_FILLED'}
RECONCILIATION_REQUIRED = 'RECONCILIATION_REQUIRED'
PARTIAL_EXTERNAL_EXIT = 'PARTIAL_EXTERNAL_EXIT'
MANUAL_INTERVENTION_REQUIRED = 'MANUAL_INTERVENTION_REQUIRED'
RECOVERY_EXHAUSTED = 'RECOVERY_EXHAUSTED'
ENTRY_GRACE_SECONDS = 2.0
_quote_lock = Lock()
_last_quote = -math.inf
_watch_marks = {}
_watch_errors = {}
_next_reconcile = {}
_retry_after = {}


def _today():
    return datetime.fromtimestamp(time.time(), IST).date().isoformat()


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
        path = '/marketfeed/quote' if fresh_only else '/marketfeed/ltp'
        with _quote_lock:
            if os.getenv('QUANT_UI_OFFLINE') == '1':
                time.sleep(max(0, 1.05 - (time.monotonic() - _last_quote)))
                _last_quote = time.monotonic()
                return _request('POST', path, client, access_token, batch)
            from quant_workspace import trading_root

            # Both processes use Dhan's same account-level quote rate limit.
            stamp = trading_root() / '.publication' / 'quote-request.json'
            with serialized_file_lock(stamp.with_suffix('.lock')):
                try:
                    previous = float(json.loads(stamp.read_text(encoding='utf-8')))
                except FileNotFoundError:
                    previous = 0
                except (TypeError, ValueError):
                    previous = time.time()
                elapsed = max(0, time.time() - previous)
                time.sleep(max(0, 1.05 - elapsed))
                _json(stamp, time.time())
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
            now = datetime.fromtimestamp(time.time(), IST)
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
    return dict(timestamp=datetime.fromtimestamp(time.time(), IST).isoformat(timespec='seconds'), position_id=position['id'],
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
    if quotes is None:
        local = _watch_marks.get((root, ledger))
        if local is None:
            _, quotes = worker_marks(root, ledger.positions, time.time())
        else:
            acquired, marks = local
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


def watcher_issue(root, now):
    from quant_ce_pe_basket import basket_monitor_heartbeat, basket_monitor_status

    running, error = basket_monitor_status(root)
    if not running:
        return 'The risk watcher is stopped.'
    heartbeat = basket_monitor_heartbeat(root)
    if heartbeat is None or not 0 <= now - heartbeat <= WATCHER_MAX_AGE:
        return 'The risk watcher heartbeat is stale.'
    return error


def live_entry_issue(root, segments, eod_exit_time=None, *, now=None):
    """Check the session and worker state without making a broker call."""
    from quant_calendar import regular_session

    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, IST)
    for segment in set(segments):
        mcx = segment == 'MCX_COMM'
        default = MCX_EOD_EXIT_TIME if mcx else EQUITY_EOD_EXIT_TIME
        opens = clock_time(9, 0) if mcx else clock_time(9, 15)
        closes = clock_time(23, 30) if mcx else clock_time(15, 30)
        cutoff = clock_time.fromisoformat(eod_exit_time or default)
        regular = regular_session(local.date())
        if mcx and local.year == 2026:
            shift_closures = _MCX_AM_CLOSED_2026 if local.hour < 17 else _MCX_PM_CLOSED_2026
            day = local.date().isoformat()
            regular = local.weekday() < 5 and day not in _MCX_CLOSED_2026 and day not in shift_closures
        if not regular or not opens <= local.time() < closes:
            return 'LIVE BUY is outside the regular market session.'
        if local.time() >= cutoff:
            return f'LIVE BUY is blocked at or after the {cutoff:%H:%M} IST EOD cutoff.'
    return watcher_issue(root, now)


def _account_ledger_issue(root, client):
    from quant_ce_pe_basket import DONE, _read as read_baskets
    from quant_mcx_options import MCX_LEDGER

    for ledger in (EQUITY_LEDGER, MCX_LEDGER):
        positions = [p for p in load_manual_positions(root, ledger=ledger) if p.get('client_id') == client]
        for basket in read_baskets(root, ledger):
            if basket.get('client_id') != client or basket['status'] in DONE:
                continue
            if basket['status'] in ('ENTRY_PENDING', 'EXIT_PENDING'):
                return 'An unresolved LIVE basket entry or exit is in progress.'
            if basket.get('error'):
                return f"An active LIVE basket has an unresolved issue. {basket['error']}"
            positions.extend(basket['legs'].values())
        for position in positions:
            if _open_order(position):
                return 'The account has an unresolved LIVE buy or sell in its ledger.'
            latest = position['exit_orders'][-1] if position['exit_orders'] else {}
            if position['quantity'] and (position.get('reconciliation_status') == RECONCILIATION_REQUIRED or
                    position.get('exit_alert') or any(latest.get(field) for field in
                                                       ('recovery_alert', 'recovery_retry', 'recovery_attempt'))):
                return 'The account has a position that requires reconciliation or exit recovery.'
    return None


def _broker_order_book(credentials):
    code, orders = _request('GET', '/orders', *credentials)
    if code != 200 or not isinstance(orders, list) or any(not isinstance(row, dict) for row in orders):
        raise ValueError('Could not verify the Dhan order book.')
    return orders


def live_submission_lock(root):
    return serialized_file_lock(Path(root) / '.publication' / 'live-entry.lock')


def require_live_entry(root, credentials, contracts, eod_exit_time=None):
    keys = tuple((row['exchange_segment'], str(row['security_id'])) for row in contracts)
    segments = tuple(segment for segment, _ in keys)
    issue = live_entry_issue(root, segments, eod_exit_time) or _account_ledger_issue(root, credentials[0])
    if issue:
        raise ValueError(issue)
    health = read_worker_health(root)
    if health and health.get('state') == 'running':
        broker = health.get('broker_readiness')
        if not isinstance(broker, dict) or broker.get('account') != account_tag(credentials[0]):
            raise ValueError('The risk worker is monitoring a different broker account.')
    if any(str(order.get('orderStatus', '')).upper() not in TERMINAL for order in _broker_order_book(credentials)):
        raise ValueError('The Dhan account has an unresolved broker order.')
    quotes = _fresh_entry_quotes(keys)
    if any(_price(quotes.get(key)) is None for key in keys):
        raise ValueError('LIVE BUY requires fresh broker quotes for every entry leg.')
    if issue := live_entry_issue(root, segments, eod_exit_time) or _account_ledger_issue(root, credentials[0]):
        raise ValueError(issue)
    return quotes


def _fresh_entry_quotes(keys):
    return fetch_market_ltps(keys, fresh_only=True)


def _fill_status(position):
    entry = position['entry_order']
    exit_orders = position['exit_orders']
    bought = entry['filled_qty']
    sold = sum(order['filled_qty'] for order in exit_orders)
    sell_value = sum(order['filled_qty'] * (order.get('fill_price') or 0) for order in exit_orders)
    entry_price = entry.get('fill_price')
    external = position.get('external_closed_qty', 0)
    position.update(entry_price=entry_price, exit_price=sell_value / sold if sold else None,
                    quantity=bought - sold - external,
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
    details = [detail for order in [position['entry_order'], *position['exit_orders']]
               if (detail := broker_failure_text(order))]
    if position.get('reconciliation_detail'):
        details.append(position['reconciliation_detail'])
    if position.get('exit_alert'):
        details.append(position['exit_alert'])
    details.extend(order['recovery_alert'] for order in position['exit_orders'] if order.get('recovery_alert'))
    return ' / '.join(dict.fromkeys(details))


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


def _broker_count(value):
    return 0 if value in (0, '0') and not isinstance(value, bool) else _integer(value)


def _apply_response(order, code, body, *, strict_exit=False):
    if code is None or not isinstance(body, dict):
        return
    if not 200 <= code < 300:
        return
    broker_id = str(body.get('orderId') or '')
    if ((broker_id and order.get('id') and broker_id != order['id']) or
            (body.get('correlationId') and order.get('correlation_id') and
             body['correlationId'] != order['correlation_id'])):
        return
    if broker_id:
        order['id'] = broker_id
    status = str(body.get('orderStatus', '')).upper()
    if status == 'FAILED':
        status = 'REJECTED'
    if not status:
        return
    filled = body.get('filledQty')
    fill_price = _price(body.get('averageTradedPrice'))
    if strict_exit and status in TERMINAL:
        cumulative = _broker_count(filled)
        if (not order.get('id') or cumulative is None or
                not order['filled_qty'] <= cumulative <= order['quantity'] or
                (cumulative > order['filled_qty'] and not fill_price)):
            return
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
    _apply_response(order, code, body, strict_exit='pending_deadline_at' in order)
    if code is not None and 400 <= code < 500 and code not in (408, 409, 429) and not order.get('id'):
        order['status'] = 'REJECTED'
    if 'pending_deadline_at' in order:
        order['submission_outcome'] = ('BROKER_ORDER_KNOWN' if order.get('id') else
                                       'REJECTED' if order['status'] == 'REJECTED' else 'UNKNOWN_POST_OUTCOME')


def live_order_path(order):
    return '/orders/' + (order.get('id') or 'external/' + order['correlation_id'])


def _refresh_order(order, credentials, *, strict_exit=False):
    path = live_order_path(order)
    code, body = _request('GET', path, *credentials)
    record_broker_failure(order, 'GET', path, code, body)
    if not strict_exit and isinstance(body, dict):
        status = str(body.get('orderStatus')).upper()
        if status in {'CANCELLED', 'EXPIRED'} or (status == 'REJECTED' and order['filled_qty']):
            reported = body.get('filledQty')
            filled = 0 if reported in (0, '0') else _integer(reported)
            if filled is None or not order['filled_qty'] <= filled <= order['quantity']:
                return path, code, body  # Wait for a valid cumulative fill on the terminal order.
    # Correlation lookup must resolve to a broker ID before the state becomes actionable.
    if not strict_exit or order.get('id') or (isinstance(body, dict) and body.get('orderId')):
        _apply_response(order, code, body, strict_exit=strict_exit)
    return path, code, body


def _exit_deadlines(order, now):
    submitted = order.setdefault('submitted_at', order.get('pending_seen_at') or now)
    order.setdefault('pending_deadline_at', submitted + EXIT_PENDING_TIMEOUT)
    order.setdefault('reconciliation_deadline_at', submitted + EXIT_RECONCILIATION_TIMEOUT)
    order['submission_outcome'] = 'BROKER_ORDER_KNOWN' if order.get('id') else 'UNKNOWN_POST_OUTCOME'


def _recover_pending_exit(order, credentials, now, persist, audit):
    """Cancel at most once, then use a GET with confirmed cumulative fills."""
    _exit_deadlines(order, now)
    if not order.get('id') and not order.get('correlation_id'):
        order['recovery_alert'] = f'{MANUAL_INTERVENTION_REQUIRED}: SELL has no order or correlation ID.'
        return
    past_timeout = now >= order['pending_deadline_at']
    result = _refresh_order(order, credentials, strict_exit=True)
    audit('GET', *result)
    if order.get('id'):
        order['submission_outcome'] = 'BROKER_ORDER_KNOWN'
    if order['status'] in TERMINAL:
        if order['filled_qty'] == order['quantity']:
            order.pop('recovery_alert', None)
        elif now >= order['reconciliation_deadline_at']:
            order['recovery_alert'] = f'{RECOVERY_EXHAUSTED}: SELL {order["id"]} settled after its recovery deadline.'
        elif past_timeout and not order.get('recovery_alert'):
            order['recovery_retry'] = True
        return
    if now >= order['reconciliation_deadline_at']:
        reference = order.get('id') or order['correlation_id']
        order['recovery_alert'] = (
            f"{RECOVERY_EXHAUSTED}: SELL {reference} has no verified final fill."
            if order.get('id') else
            f"{MANUAL_INTERVENTION_REQUIRED}: SELL POST outcome is unknown for {reference}.")
        return
    path, code, body = result
    if (not past_timeout or not order.get('id') or order.get('cancel_requested_at') is not None or
            code != 200 or not isinstance(body, dict) or
            str(body.get('orderId') or '') != order['id'] or
            (body.get('correlationId') and body['correlationId'] != order['correlation_id']) or
            str(body.get('orderStatus', '')).upper() not in OPEN_EXIT_STATUSES):
        return
    order['cancel_requested_at'] = now
    persist()
    path = live_order_path(order)
    code, body = _request('DELETE', path, *credentials)
    record_broker_failure(order, 'DELETE', path, code, body)
    audit('DELETE', path, code, body)
    # A DELETE acknowledgement can race a fill. Only the next order lookup
    # can confirm both the terminal state and the quantity already sold.


def _submit(root, positions, position, side, quantity, order_type, price, credentials, ledger, *,
            reason=None, recovery=False):
    client, token = credentials
    order = new_live_order('manual', quantity)
    payload = live_order_payload(order, position, side, order_type, price, client)
    if side == 'BUY':
        position['entry_order'] = order
    else:
        order.update(reason=reason, recovery_attempt=recovery)
        _exit_deadlines(order, time.time())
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
        if mode == 'LIVE':
            with live_submission_lock(root):
                require_live_entry(root, credentials, (position,))
                positions.append(position)
                return _submit(root, positions, position, 'BUY', quantity, order_type, price, credentials, ledger)
        positions.append(position)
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


def _open_order(position):
    return any(order['status'] not in TERMINAL for order in [position['entry_order'], *position['exit_orders']])


def _unproven_quantity(position, detail):
    position.update(reconciliation_status=RECONCILIATION_REQUIRED,
                    reconciliation_detail=f'{RECONCILIATION_REQUIRED}: {detail}')
    return False


def unresolved_contract_order(position, credentials):
    key = _position_key(position)
    for order in _broker_order_book(credentials):
        if str(order.get('orderStatus', '')).upper() not in TERMINAL:
            fields = (str(order.get('securityId') or ''), order.get('exchangeSegment'), order.get('productType'))
            if not all(fields) or fields == key:
                return True
    return False


def _external_sale_evidence(position, held, credentials, now):
    """Attribute day trades only when they reproduce this sole owner's net position."""
    entered = datetime.fromtimestamp(position['entered_at_epoch'], IST)
    if entered.date() != datetime.fromtimestamp(now, IST).date():
        return None
    entry = position['entry_order']
    if not entry.get('id'):
        return None
    known = {entry['id']: ('BUY', entry['filled_qty'])}
    known.update({order['id']: ('SELL', order['filled_qty']) for order in position['exit_orders'] if order.get('id')})
    code, trades = _request('GET', '/trades', *credentials)
    if code != 200 or not isinstance(trades, list) or any(not isinstance(row, dict) for row in trades):
        return None
    key = _position_key(position)
    if unresolved_contract_order(position, credentials):
        return None
    seen = set()
    filled = dict.fromkeys(known, 0)
    entry_times = []
    external = []
    for row in trades:
        if (str(row.get('securityId')), row.get('exchangeSegment'), row.get('productType')) != key:
            continue
        order_id = str(row.get('orderId') or '')
        trade_id = str(row.get('exchangeTradeId') or '')
        quantity = _integer(row.get('tradedQuantity'))
        side = row.get('transactionType')
        try:
            stamp = datetime.fromisoformat(row['exchangeTime'])
        except (KeyError, TypeError, ValueError):
            return None
        stamp = stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)
        if (not order_id or not trade_id or not quantity or trade_id in seen or
                stamp.date() != entered.date() or stamp.timestamp() > now + 2):
            return None
        seen.add(trade_id)
        if order_id in known and known[order_id][0] == side:
            filled[order_id] += quantity
            if order_id == entry['id']:
                entry_times.append(stamp)
        elif side == 'SELL' and order_id not in known:
            external.append((stamp, quantity, trade_id))
        else:
            return None
    if (not entry_times or not external or any(filled[key] != qty for key, (_, qty) in known.items()) or
            min(stamp for stamp, _, _ in external) < max(entry_times)):
        return None
    sold_outside = sum(qty for _, qty, _ in external)
    if (sold_outside < position.get('external_closed_qty', 0) or
            entry['filled_qty'] - sum(qty for side, qty in known.values() if side == 'SELL') - sold_outside != held):
        return None
    return sold_outside, sorted(trade_id for _, _, trade_id in external)


def reconcile_live_quantity(position, tracked, rows, credentials, now):
    """Reconcile account net quantity without allocating another local owner's holdings."""
    key = _position_key(position)
    owners = [owner for owner in tracked if _position_key(owner) == key]
    held = _broker_net_quantity(rows, position)
    owned = sum(owner['quantity'] for owner in owners)
    if any(owner is not position and _open_order(owner) for owner in owners):
        position.pop('empty_position_seen_at', None)
        return _unproven_quantity(position, 'Another tracked order for this contract is unresolved.')
    if held >= owned:
        position.pop('empty_position_seen_at', None)
        if position.get('reconciliation_status') == RECONCILIATION_REQUIRED:
            position.pop('reconciliation_status', None)
            position.pop('reconciliation_detail', None)
        return True
    if held == 0:
        first = position.setdefault('empty_position_seen_at', now)
        if now - first < AUTO_RETRY_SECONDS:
            return _unproven_quantity(position, 'Dhan reported zero holdings. Waiting for a separate position check.')
        adjustment = position.get('external_closed_qty', 0) + position['quantity']
        evidence = {'kind': 'corroborated_zero', 'first_seen_at': first, 'verified_at': now}
    elif held > 0 and sum(owner['quantity'] > 0 for owner in owners) == 1:
        position.pop('empty_position_seen_at', None)
        verified = _external_sale_evidence(position, held, credentials, now)
        if verified is None:
            return _unproven_quantity(position, f'Dhan reports {held} of {owned}; trade evidence does not establish ownership.')
        adjustment, trade_ids = verified
        evidence = {'kind': 'verified_external_trades', 'trade_ids': trade_ids, 'verified_at': now}
    else:
        position.pop('empty_position_seen_at', None)
        return _unproven_quantity(position, f'Dhan reports {held} of {owned}; the remaining quantity cannot be allocated safely.')
    position.update(external_closed_qty=adjustment, external_reconciliation=evidence)
    _fill_status(position)
    remaining = position['quantity']
    status = PARTIAL_EXTERNAL_EXIT if remaining else 'EXTERNAL_EXIT_CONFIRMED'
    position.update(reconciliation_status=status,
                    reconciliation_detail=f'{status}: {adjustment} externally closed, {remaining} verified remaining.')
    return True


def _check_broker_quantity(root, position, positions, credentials, ledger, *, recovery=False):
    client = credentials[0]
    tracked = [p for p in positions if p.get('client_id') == client]
    from quant_ce_pe_basket import _read as read_baskets
    tracked.extend(leg for basket in read_baskets(root, ledger) if basket.get('client_id') == client
                   for leg in basket['legs'].values())
    try:
        if recovery and unresolved_contract_order(position, credentials):
            return _unproven_quantity(position, 'Dhan reports a competing unresolved order for this contract.')
        return reconcile_live_quantity(position, tracked, _broker_positions(credentials), credentials, time.time())
    except (OSError, ValueError) as exc:
        return _unproven_quantity(position, str(exc))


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
                         ledger=EQUITY_LEDGER, _resume_entry_exit=False, _resume_recovery=False):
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
        if _resume_recovery and _recovery_reason(position, time.time()) != reason:
            raise ValueError('The saved exit is not ready for automatic recovery.')
        if automated and (position.get('auto_exit_reason') != reason or
                          (reason != 'EOD_EXIT' and not position.get('auto_exit_enabled'))):
            raise ValueError('The position has no matching automatic exit signal.')
        if position['mode'] == 'LIVE':
            if automated and not _auto_retry_ready(position, time.time()):
                raise ValueError('An automatic square-off attempt is pending a retry.')
            if reason == 'EOD_EXIT':
                consent = _needs_eod_exit(position, time.time())
            elif _resume_recovery:
                consent = True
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
            previous = position['exit_orders'][-1] if position['exit_orders'] else {}
            recovery = _resume_recovery or any(previous.get(key) for key in
                                               ('recovery_alert', 'recovery_retry', 'recovery_attempt'))
            if not _check_broker_quantity(root, position, positions, credentials, ledger, recovery=recovery):
                _save(root, positions, [], ledger)
                raise ValueError(position['reconciliation_detail'])
            if not position['quantity']:
                position['exit_reason'] = 'EXTERNAL_POSITION_DRIFT'
                _save(root, positions, [], ledger)
                return dict(position)
            position.pop('exit_alert', None)
            with live_submission_lock(root):
                return _submit(root, positions, position, 'SELL', position['quantity'], 'MARKET', 0,
                               credentials, ledger, reason=reason, recovery=_resume_recovery)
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
    if not any(_pending_order_check(p) for p in positions):
        return
    client, token = _credentials()
    if not (client and token):
        raise ValueError('Dhan credentials are required to refresh LIVE order status.')
    with publication_lock(root, ledger.manual_namespace):
        recover_publication(root, ledger.manual_namespace, _locked=True)
        positions = _read_positions(root, ledger)
        events = []
        for position in positions:
            if position.get('client_id') != client or not _pending_order_check(position):
                continue
            orders = [('BUY', position['entry_order'])] + [('SELL', order) for order in position['exit_orders']]
            for side, order in orders:
                if order['status'] in TERMINAL:
                    continue
                before = dict(order)
                def audit(method, path, code, body):
                    _fill_status(position)
                    if not auto_only or order != before or method == 'DELETE':
                        events.append(_event(position, side, order, method=method, path=path, code=code, response=body))

                def persist():
                    _fill_status(position)
                    _save(root, positions, events, ledger)
                    events.clear()

                if side == 'SELL':
                    _recover_pending_exit(order, (client, token), time.time(), persist, audit)
                    if order != before and not events:
                        persist()
                else:
                    audit('GET', *_refresh_order(order, (client, token)))
        if events:
            _save(root, positions, events, ledger)


def _pending_order_check(position):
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
    root = Path(root).resolve()
    if issue := _watch_errors.get((root, position_id)):
        return issue
    health = read_worker_health(root)
    if health and health.get('state') == 'running' and is_fresh(health.get('heartbeat_at'), time.time(), WATCHER_MAX_AGE):
        errors = health.get('manual_errors')
        if isinstance(errors, dict):
            return errors.get(position_id)
    return None


def _auto_attempts(position):
    return [order for order in position['exit_orders'] if order.get('reason') in AUTO_REASONS]


def _auto_retry_ready(position, now):
    attempts = _auto_attempts(position)
    return len(attempts) < MAX_AUTO_ATTEMPTS and (
        not attempts or now - attempts[-1].get('submitted_at', 0) >= AUTO_RETRY_SECONDS)


def _recovery_reason(position, now):
    orders = position['exit_orders']
    if not orders or position['status'] != 'OPEN' or len(orders) >= MAX_AUTO_ATTEMPTS:
        return None
    order = orders[-1]
    if (order.get('recovery_retry') or order.get('recovery_attempt')) and not order.get('recovery_alert'):
        if now - order['submitted_at'] >= AUTO_RETRY_SECONDS and now < order['reconciliation_deadline_at']:
            return order.get('reason', 'MANUAL_EXIT')
    return None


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
                    signals.append((position['id'], None, reason, True, False))
                continue
            orders = position['exit_orders']
            if position['mode'] == 'LIVE' and position['status'] == 'OPEN' and orders:
                last = orders[-1]
                if last.get('recovery_alert'):
                    continue
                if last.get('recovery_retry') or last.get('recovery_attempt'):
                    if len(orders) >= MAX_AUTO_ATTEMPTS or now >= last['reconciliation_deadline_at']:
                        alert = f'{RECOVERY_EXHAUSTED}: {position["quantity"]} remain after {len(orders)} SELL attempts.'
                        changed |= position.get('exit_alert') != alert
                        position['exit_alert'] = alert
                    elif (reason := _recovery_reason(position, now)) and time.monotonic() >= _retry_after.get(key, 0):
                        signals.append((position['id'], None, reason, False, True))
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
                signals.append((position['id'], ltp, reason, False, False))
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
    pending = [p for p in positions if _pending_order_check(p)]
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
    recovering = any(p['status'] == 'OPEN' and p['exit_orders'] and
                     (p['exit_orders'][-1].get('recovery_retry') or p['exit_orders'][-1].get('recovery_attempt'))
                     for p in positions)
    if not keys and not due and not recovering and not any(p.get('pending_entry_exit') for p in positions):
        _watch_marks.pop(book, None)
        return positions
    if quotes is None:
        fresh = any(p['mode'] == 'LIVE' and _is_watched(p) for p in positions)
        quotes = (fetch_market_ltps(keys, fresh_only=True) if fresh else fetch_market_ltps(keys)) if keys else {}
    _watch_marks[book] = (time.monotonic(), quotes)
    for position_id, ltp, reason, resume, recovery in _auto_exit_signals(root, quotes, ledger):
        key = root, position_id
        try:
            result = exit_manual_position(position_id, ltp=ltp, reason=reason, root=root, ledger=ledger,
                                          live_confirmed=resume and reason == 'MANUAL_EXIT', _resume_entry_exit=resume,
                                          _resume_recovery=recovery)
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
