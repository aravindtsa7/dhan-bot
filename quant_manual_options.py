"""Exact Dhan option lookup, quotes and a manual order ledger."""
import csv
from datetime import date, datetime
from functools import lru_cache
from io import StringIO
import json
import math
import os
from pathlib import Path
from threading import Lock
import time
from uuid import uuid4

from dotenv import load_dotenv
import pandas as pd
import requests

from paper_feed import IST
from quant_publication import publication_lock, publish_files, recover_publication

LAKE = Path(__file__).resolve().parent / 'data_lake'
PAPER_ROOT = LAKE / 'paper_trades'
API = 'https://api.dhan.co/v2'
UNDERLYINGS = {'NIFTY': ('NSE_FNO', 13), 'BANKNIFTY': ('NSE_FNO', 25), 'SENSEX': ('BSE_FNO', 51)}
TERMINAL = {'TRADED', 'REJECTED', 'CANCELLED', 'EXPIRED'}
POSITIONS = 'manual_positions.json'
ORDERS = 'manual_orders.csv'
COLUMNS = ('timestamp', 'position_id', 'symbol', 'mode', 'side', 'status', 'order_id',
           'correlation_id', 'filled_qty', 'fill_price', 'realized_pnl', 'method', 'path',
           'http_status', 'request', 'response')
_quote_lock = Lock()
_auth_lock = Lock()
_last_quote = -math.inf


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


def _master(path, lake_root):
    if path is None:
        root = Path(lake_root)
        candidates = (root / 'api-scrip-master.csv', root / 'scrip_master' / 'master.csv',
                      root / 'paper_trades' / 'master.csv')
        path = next((file for file in candidates if file.is_file()), None)
        if path is None:
            return ()
    path = Path(path).resolve()
    info = path.stat()
    return _read_master(path, info.st_mtime_ns, info.st_size)


@lru_cache(maxsize=4)
def _read_master(path, mtime_ns, size):
    frame = pd.read_csv(path, dtype=str, keep_default_na=False, encoding='utf-8-sig')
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
    load_dotenv(LAKE.parent / '.env')
    return (os.getenv('DHAN_CLIENT_ID', '').strip(), os.getenv('DHAN_ACCESS_TOKEN', '').strip())


def _request(method, path, client, token, payload=None):
    headers = {'access-token': token, 'client-id': client, 'Accept': 'application/json'}
    transport = {'POST': requests.post, 'GET': requests.get, 'DELETE': requests.delete}[method]
    kwargs = {'json': payload} if payload is not None else {}
    try:
        response = transport(API + path, headers=headers, timeout=(3, 5),
                             allow_redirects=False, **kwargs)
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
        if code in (401, 403):
            from step6_paper_trader import refresh_access_token
            with _auth_lock:
                refreshed = refresh_access_token(client, token)
            if refreshed:
                token = refreshed
                code, body = request(token, batch)
        if code == 200 and isinstance(body, dict) and isinstance(body.get('data'), dict):
            now = datetime.now(IST)
            for segment, ids in batch.items():
                quotes = body['data'].get(segment)
                if not isinstance(quotes, dict):
                    continue
                for sid in map(str, ids):
                    tick = quotes.get(sid)
                    price = _price(tick.get('last_price')) if isinstance(tick, dict) else None
                    if price is not None and (not fresh_only or _recent_trade(tick.get('last_trade_time'), now)):
                        prices[segment, sid] = price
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


def _read_positions(root):
    try:
        data = json.loads((root / POSITIONS).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError('Invalid manual positions ledger.')
    return data


def _read_orders(root):
    try:
        with (root / ORDERS).open(encoding='utf-8', newline='') as source:
            reader = csv.DictReader(source)
            if tuple(reader.fieldnames or ()) != COLUMNS:
                raise ValueError('Invalid manual order history.')
            return list(reader)
    except FileNotFoundError:
        return []


def _save(root, positions, events):
    orders = _read_orders(root)
    stream = StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(orders + events)
    publish_files(root, 'manual_options', {
        POSITIONS: json.dumps(positions, indent=2, allow_nan=False).encode(),
        ORDERS: stream.getvalue().encode(),
    }, _locked=True)


def _event(position, side, order, *, method='', path='', code=None, request=None, response=None):
    return dict(timestamp=datetime.now(IST).isoformat(timespec='seconds'), position_id=position['id'],
                symbol=position['trading_symbol'], mode=position['mode'], side=side,
                status=order['status'], order_id=order.get('id'), correlation_id=order.get('correlation_id'),
                filled_qty=order['filled_qty'], fill_price=order.get('fill_price'),
                realized_pnl=position['realized_pnl'] if side == 'SELL' else None,
                method=method, path=path, http_status=code,
                request=json.dumps(request) if request is not None else '',
                response=json.dumps(response) if response is not None else '')


def _snapshot(root):
    if not (root / '.publication' / 'manual_options' / 'journal.json').exists() and not (
            root / POSITIONS).exists() and not (root / ORDERS).exists():
        return [], []
    with publication_lock(root, 'manual_options'):
        recover_publication(root, 'manual_options', _locked=True)
        return _read_positions(root), _read_orders(root)


def load_manual_positions(root=PAPER_ROOT, *, quotes=None):
    positions, _ = _snapshot(Path(root))
    return [_mark(position, quotes or {}) for position in positions]


def load_manual_order_history(root=PAPER_ROOT, *, limit=20):
    _, events = _snapshot(Path(root))
    return list(reversed(events[-limit:]))


def _mark(position, quotes):
    ltp = _price(quotes.get((position['exchange_segment'], position['security_id'])))
    quantity = position['quantity']
    pnl = None if not quantity or ltp is None else round((ltp - position['entry_price']) * quantity, 2)
    return dict(position, current_ltp=ltp, unrealized_pnl=pnl)


def _credentials_for_live(confirmed):
    if not confirmed:
        raise ValueError('Confirm Live Real-Money Order before submitting a LIVE order.')
    client, token = _credentials()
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
                    quantity=bought - sold, realized_pnl=round(sell_value - sold * (entry_price or 0), 2))
    if entry['status'] not in TERMINAL:
        position['status'] = 'ENTRY PENDING'
    elif any(order['status'] not in TERMINAL for order in exit_orders):
        position['status'] = 'EXIT PENDING'
    elif position['quantity']:
        position['status'] = 'OPEN'
    else:
        position['status'] = 'CLOSED' if bought else entry['status']


def _apply_response(order, code, body):
    if code is None or not isinstance(body, dict):
        return
    if not 200 <= code < 300:
        return
    if body.get('orderId'):
        order['id'] = str(body['orderId'])
    status = str(body.get('orderStatus', '')).upper()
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
    _apply_response(order, code, body)
    if code is not None and 400 <= code < 500 and code not in (408, 409, 429) and not order.get('id'):
        order['status'] = 'REJECTED'


def live_order_path(order):
    return '/orders/' + (order.get('id') or 'external/' + order['correlation_id'])


def _submit(root, positions, position, side, quantity, order_type, price, credentials):
    client, token = credentials
    order = new_live_order('manual', quantity)
    payload = live_order_payload(order, position, side, order_type, price, client)
    if side == 'BUY':
        position['entry_order'] = order
    else:
        position['exit_orders'].append(order)
    _fill_status(position)
    _save(root, positions, [_event(position, side, order, method='POST', path='/orders', request=payload)])
    code, body = _request('POST', '/orders', client, token, payload)
    apply_live_submission(order, code, body)
    _fill_status(position)
    _save(root, positions, [_event(position, side, order, method='POST', path='/orders', code=code, response=body)])
    return dict(position)


def place_manual_option_order(contract, lots=1, *, mode='PAPER', order_type='MARKET', limit_price=None,
                              product='INTRADAY', stop_loss=None, target=None, ltp=None,
                              live_confirmed=False, root=PAPER_ROOT):
    lots = _integer(lots)
    lot_size = _integer(contract['lot_size'])
    sid = _integer(contract['security_id'])
    if not (lots and lot_size and sid):
        raise ValueError('Lots, lot size and security ID must be positive integers.')
    if (mode not in ('PAPER', 'LIVE') or order_type not in ('MARKET', 'LIMIT') or
            product not in ('INTRADAY', 'MARGIN') or contract['option_type'] not in ('CE', 'PE') or
            contract['exchange_segment'] not in ('NSE_FNO', 'BSE_FNO')):
        raise ValueError('Invalid manual trading parameters.')
    expiry = date.fromisoformat(str(contract['expiry'])).isoformat()
    if expiry < _today():
        raise ValueError('The option contract has expired.')
    price = _price(limit_price) if order_type == 'LIMIT' else 0
    if price is None:
        raise ValueError('Enter a positive limit price.')
    credentials = _credentials_for_live(live_confirmed) if mode == 'LIVE' else None
    for points in (stop_loss, target):
        if points not in (None, 0) and _price(points) is None:
            raise ValueError('Stop loss and target points must be positive.')
    quantity = lot_size * lots
    position = dict(contract, id=uuid4().hex, security_id=str(sid), lot_size=lot_size, mode=mode,
                    product=product, lots=lots, side='BUY', exit_orders=[],
                    stop_loss=_price(stop_loss), target=_price(target),
                    created_at=datetime.now(IST).isoformat(timespec='seconds'))
    if mode == 'LIVE':
        position['client_id'] = credentials[0]
    else:
        quote = _price(ltp)
        if quote is None:
            quote = fetch_option_ltp(sid, contract['exchange_segment'])
        fill = min(quote, price) if quote and price else quote or price
        if not fill:
            raise ValueError('LTP is unavailable. Refresh the quote or enter a PAPER limit price.')
        position['entry_order'] = _filled_order(quantity, fill)
    root = Path(root)
    with publication_lock(root, 'manual_options'):
        recover_publication(root, 'manual_options', _locked=True)
        positions = _read_positions(root)
        if mode == 'LIVE' and any(
                p.get('client_id') == credentials[0] and p['security_id'] == str(sid)
                and p['exchange_segment'] == contract['exchange_segment'] and p['product'] == product
                and p['entry_order']['status'] == 'UNCONFIRMED' for p in positions):
            raise ValueError('Refresh the unresolved LIVE buy for this contract before submitting another.')
        positions.append(position)
        if mode == 'LIVE':
            return _submit(root, positions, position, 'BUY', quantity, order_type, price, credentials)
        _fill_status(position)
        _save(root, positions, [_event(position, 'BUY', position['entry_order'])])
        return _mark(position, {(position['exchange_segment'], str(sid)): quote})


def _check_broker_quantity(position, positions, credentials):
    client, token = credentials
    if client != position['client_id']:
        raise ValueError('This LIVE position belongs to a different Dhan client ID.')
    code, rows = _request('GET', '/positions', client, token)
    if code != 200 or not isinstance(rows, list):
        raise ValueError('Unable to verify the open quantity at Dhan.')
    def position_key(row):
        return row['security_id'], row['exchange_segment'], row['product']

    key = position_key(position)
    available = sum(int(row.get('netQty') or 0) for row in rows if
                    (str(row.get('securityId')), row.get('exchangeSegment'), row.get('productType')) == key)
    reserved = sum(order['quantity'] - order['filled_qty']
                   for p in positions if p.get('client_id') == client and position_key(p) == key
                   for order in p['exit_orders'] if order['status'] not in TERMINAL)
    if available - reserved < position['quantity']:
        raise ValueError('Dhan reports insufficient open quantity for this manual exit.')


def exit_manual_position(position_id, *, ltp=None, live_confirmed=False, root=PAPER_ROOT):
    root = Path(root)
    with publication_lock(root, 'manual_options'):
        recover_publication(root, 'manual_options', _locked=True)
        positions = _read_positions(root)
        position = next((p for p in positions if p['id'] == position_id), None)
        if not position or position['status'] != 'OPEN':
            raise ValueError('This manual position is no longer open for exit.')
        quantity = position['quantity']
        if position['mode'] == 'LIVE':
            credentials = _credentials_for_live(live_confirmed)
            _check_broker_quantity(position, positions, credentials)
            return _submit(root, positions, position, 'SELL', quantity, 'MARKET', 0, credentials)
        price = _price(ltp) or fetch_option_ltp(position['security_id'], position['exchange_segment'])
        if price is None:
            raise ValueError('LTP is unavailable for this PAPER exit.')
        order = _filled_order(quantity, price)
        position['exit_orders'].append(order)
        _fill_status(position)
        _save(root, positions, [_event(position, 'SELL', order)])
        return dict(position)


def exit_all_manual_positions(*, quotes=None, live_confirmed=False, root=PAPER_ROOT):
    positions = [p for p in load_manual_positions(root, quotes=quotes) if p['status'] == 'OPEN']
    if any(p['mode'] == 'LIVE' for p in positions) and not live_confirmed:
        raise ValueError('Confirm Live Real-Money Order to exit all manual positions.')
    results = []
    for position in positions:
        try:
            result = exit_manual_position(position['id'], ltp=position['current_ltp'],
                                          live_confirmed=live_confirmed, root=root)
        except (OSError, ValueError) as exc:
            result = dict(position, error=str(exc))
        results.append(result)
    return results


def refresh_manual_orders(root=PAPER_ROOT):
    """Reconcile in-flight LIVE orders, including submissions with unknown outcomes."""
    root = Path(root)
    positions = load_manual_positions(root)
    if not any(p['status'] in ('ENTRY PENDING', 'EXIT PENDING') for p in positions):
        return
    client, token = _credentials()
    if not (client and token):
        raise ValueError('Dhan credentials are required to refresh LIVE order status.')
    with publication_lock(root, 'manual_options'):
        recover_publication(root, 'manual_options', _locked=True)
        positions = _read_positions(root)
        events = []
        for position in positions:
            if position.get('client_id') != client:
                continue
            orders = [('BUY', position['entry_order'])] + [('SELL', order) for order in position['exit_orders']]
            for side, order in orders:
                if order['status'] in TERMINAL:
                    continue
                path = live_order_path(order)
                code, body = _request('GET', path, client, token)
                _apply_response(order, code, body)
                _fill_status(position)
                events.append(_event(position, side, order, method='GET', path=path, code=code, response=body))
        if events:
            _save(root, positions, events)
