"""Paired option entries, combined P&L and a server-side square-off monitor."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime
from functools import lru_cache
import json
import logging
from pathlib import Path
from threading import Event, Lock, RLock, Thread
import time
from uuid import uuid4

from quant_backtester import Config, fees
import quant_manual_options as manual
from quant_publication import _json as atomic_json, publication_lock, recover_publication

FILE = 'ce_pe_baskets.json'
SIDES = ('PE', 'CE')
DONE = {'CLOSED', 'FAILED'}
ENTRY_FILL_GRACE = 15
EXIT_RETRY_DELAY = 5
EXIT_ATTEMPTS = 3
POLL_SECONDS = 1.0
_registry_lock = Lock()
_locks = {}
_monitors = {}
_marks = {}
_monitor_errors = {}
_log = logging.getLogger(__name__)


def _root(root, lake_root=manual.LAKE):
    return Path(root if root is not None else Path(lake_root) / 'paper_trades').resolve()


@contextmanager
def _writer(root):
    with _registry_lock:
        lock = _locks.setdefault(root, RLock())
    with lock, publication_lock(root, 'ce_pe_baskets'):
        yield


def _read(root):
    try:
        baskets = json.loads((root / FILE).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    if not isinstance(baskets, list) or any(not isinstance(row, dict) or 'legs' not in row for row in baskets):
        raise ValueError('Invalid CE-PE basket ledger.')
    return baskets


def _key(leg):
    return leg['exchange_segment'], leg['security_id']


def fetch_basket_quotes(contracts, *, live=False):
    keys = [_key(contract) for contract in contracts]
    return manual.fetch_market_ltps(keys, fresh_only=True) if live else manual.fetch_market_ltps(keys)


def _prices(basket, quotes):
    return {side: manual._price(quotes.get(_key(leg))) for side, leg in basket['legs'].items()}


def _stamp(now):
    return datetime.fromtimestamp(now, manual.IST).isoformat(timespec='seconds')


@lru_cache(maxsize=3)
def _fee_config(underlying):
    # BANKNIFTY shares NSE option charges and IPFT with NIFTY.
    return Config(instrument='SENSEX' if underlying == 'SENSEX' else 'NIFTY')


def _valuation(basket, prices, at):
    values = {}
    estimated = 0.0
    for side, leg in basket['legs'].items():
        ltp = prices.get(side)
        remaining = leg['quantity']
        bought = leg['entry_order']['filled_qty']
        entry = leg['entry_price']
        pnl = None
        if bought and (ltp is not None or not remaining):
            pnl = round(leg['realized_pnl'] + ((ltp - entry) * remaining if remaining else 0), 2)
            if basket['include_charges_buffer']:
                sell_value = sum(order['filled_qty'] * (order.get('fill_price') or 0)
                                 for order in leg['exit_orders'])
                liquidation = (sell_value + (ltp or 0) * remaining) / bought
                config = _fee_config(basket['underlying'])
                estimated += fees(config, entry, liquidation, bought, at[:10])['total_cost']
                exit_count = sum(bool(order['filled_qty']) for order in leg['exit_orders']) + bool(remaining)
                estimated += max(exit_count - 1, 0) * config.brokerage * (1 + config.gst_rate)
        if not bought and basket['status'] in DONE:
            pnl = 0.0
        values[side] = {'ltp': ltp, 'pnl': pnl}
    complete = all(values[side]['pnl'] is not None for side in SIDES)
    gross = round(sum(value['pnl'] for value in values.values()), 2) if complete else None
    charges = round(estimated, 2) if complete else None
    net = round(gross - charges, 2) if complete else None
    return dict(leg_marks=values, gross_mtm=gross, estimated_charges=charges, net_mtm=net,
                effective_mtm=net, checked_at=at if any(ltp is not None for ltp in prices.values()) else None)


def load_baskets(root=None):
    """Return durable basket state with the latest marks from this server process."""
    root = _root(root)
    baskets = _read(root)
    acquired_at, prices = _marks.get(root, (0, {}))
    if time.time() - acquired_at > 5:
        prices = {}
    for basket in baskets:
        if basket['status'] not in DONE:
            at = _stamp(acquired_at) if acquired_at and prices else None
            if at:
                basket.update(_valuation(basket, _prices(basket, prices), at))
    return baskets


def _finish(basket, now):
    basket['status'] = 'CLOSED' if any(leg['entry_order']['filled_qty'] for leg in basket['legs'].values()) else 'FAILED'
    basket['closed_at'] = _stamp(now)
    value = _valuation(basket, {}, basket['closed_at'])
    basket.update(realized_pnl=value['net_mtm'], gross_realized_pnl=value['gross_mtm'],
                  estimated_charges=value['estimated_charges'], error=None)


def _parallel(function, items):
    if len(items) < 2:
        return [function(item) for item in items]
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(function, items))


def _submit_pair(root, baskets, basket, orders, side, credentials):
    client, token = credentials
    work = []
    for option_type, order in orders:
        leg = basket['legs'][option_type]
        kind = leg['order_type'] if side == 'BUY' else 'MARKET'
        price = leg['limit_price'] if kind == 'LIMIT' else 0
        order['request'] = manual.live_order_payload(order, leg, side, kind, price, client)
        work.append(order)
    # Write both correlation IDs before either request. No blind retries after a timeout.
    atomic_json(root / FILE, baskets)
    responses = _parallel(lambda order: manual._request('POST', '/orders', client, token, order['request']), work)
    for order, (code, body) in zip(work, responses):
        manual.apply_live_submission(order, code, body)
        order['http_status'] = code
        if not order.get('id') or order['status'] == 'REJECTED':
            order['broker_error'] = str(body.get('errorCode') or body.get('error') or '')[:60] if isinstance(body, dict) else ''
    for leg in basket['legs'].values():
        manual._fill_status(leg)
    atomic_json(root / FILE, baskets)


def _refresh_live(basket, credentials):
    client, token = credentials
    for leg in basket['legs'].values():
        orders = [order for order in [leg['entry_order'], *leg['exit_orders']]
                  if order['status'] not in manual.TERMINAL]
        for order in orders:
            code, body = manual._request('GET', manual.live_order_path(order), client, token)
            if (isinstance(body, dict) and body.get('orderStatus') in {'CANCELLED', 'EXPIRED'}
                    and body.get('filledQty') is None):
                continue  # A cancelled order can have an unreported partial fill.
            manual._apply_response(order, code, body)
        manual._fill_status(leg)


def _live_credentials(basket):
    client, token = manual._credentials()
    if not (token and client and client == basket['client_id']):
        raise ValueError('Dhan credentials for the account that entered this basket are required.')
    return client, token


def _request_exit(basket, reason):
    if not basket.get('exit_reason'):
        basket['exit_reason'] = reason
    basket['status'] = 'EXIT_PENDING'


def _entry_complete(basket, credentials, now):
    entries = [leg['entry_order'] for leg in basket['legs'].values()]
    complete = all(order['status'] == 'TRADED' and order['filled_qty'] == order['quantity'] for order in entries)
    if complete and not basket.get('exit_reason'):
        basket['status'] = 'ACTIVE'
        basket['error'] = None
        return
    if any(order['filled_qty'] for order in entries):
        basket.setdefault('first_partial_fill_at', now)
    first_fill = basket.get('first_partial_fill_at')
    incomplete = any(order['status'] in manual.TERMINAL and order['filled_qty'] < order['quantity']
                     for order in entries)
    if incomplete or (not complete and first_fill is not None and now - first_fill >= ENTRY_FILL_GRACE):
        _request_exit(basket, 'ENTRY_INCOMPLETE')
    if not basket.get('exit_reason'):
        basket['status'] = 'ENTRY_PENDING'
        return
    client, token = credentials
    for order in entries:
        if (order['status'] not in manual.TERMINAL and order.get('id') and
                now - order.get('cancel_attempted_at', 0) >= EXIT_RETRY_DELAY):
            manual._request('DELETE', manual.live_order_path(order), client, token)
            order['cancel_attempted_at'] = now
    if any(order['status'] not in manual.TERMINAL for order in entries):
        basket['error'] = 'Waiting for Dhan to confirm both entry orders before unwinding.'


def _verify_live_quantities(root, baskets, basket, credentials):
    client, token = credentials
    code, rows = manual._request('GET', '/positions', client, token)
    if code != 200 or not isinstance(rows, list):
        raise ValueError('Dhan open quantities could not be verified.')
    tracked = [leg for other in baskets if other.get('client_id') == client and other['status'] not in DONE
               for leg in other['legs'].values()]
    tracked.extend(p for p in manual._read_positions(root) if p.get('client_id') == client)
    for leg in basket['legs'].values():
        if not leg['quantity']:
            continue
        key = _key(leg), leg['product']
        owned = sum(p['quantity'] for p in tracked if (_key(p), p['product']) == key)
        held = sum(int(row.get('netQty') or 0) for row in rows if isinstance(row, dict) and
                   ((row.get('exchangeSegment'), str(row.get('securityId'))), row.get('productType')) == key)
        if held < owned:
            raise ValueError(f"Dhan reports insufficient open quantity for {leg['trading_symbol']}.")


def _live_exit(root, baskets, basket, credentials, now, *, force=False):
    legs = basket['legs']
    if any(leg['entry_order']['status'] not in manual.TERMINAL for leg in legs.values()):
        return
    if any(order['status'] not in manual.TERMINAL for leg in legs.values() for order in leg['exit_orders']):
        return
    remaining = [(side, leg) for side, leg in legs.items() if leg['quantity']]
    if not remaining:
        _finish(basket, now)
        return
    if not force and now < basket.get('next_exit_check', 0):
        return
    if not force and any(len(leg['exit_orders']) >= EXIT_ATTEMPTS for _, leg in remaining):
        basket['error'] = 'A live leg remains open after repeated exits. Check Dhan before retrying.'
        return
    basket['next_exit_check'] = now + EXIT_RETRY_DELAY
    try:
        with publication_lock(root, 'manual_options'):
            recover_publication(root, 'manual_options', _locked=True)
            _verify_live_quantities(root, baskets, basket, credentials)
            orders = []
            for side, leg in remaining:
                order = manual.new_live_order('basket', leg['quantity'])
                leg['exit_orders'].append(order)
                orders.append((side, order))
            basket['error'] = None
            _submit_pair(root, baskets, basket, orders, 'SELL', credentials)
    except (OSError, ValueError) as exc:
        basket['error'] = str(exc)
        return
    if not any(leg['quantity'] or leg['status'] == 'EXIT PENDING' for leg in legs.values()):
        _finish(basket, now)


def _paper_exit(basket, prices, now):
    if any(prices[side] is None for side in SIDES):
        raise ValueError('A current quote is required for both PAPER legs before square-off.')
    for side, leg in basket['legs'].items():
        leg['exit_orders'].append(manual._filled_order(leg['quantity'], prices[side]))
        manual._fill_status(leg)
    _finish(basket, now)


def _close(root, baskets, basket, prices, reason, now, *, force=False):
    if basket['mode'] == 'PAPER':
        basket['exit_reason'] = reason
        _paper_exit(basket, prices, now)
    else:
        _request_exit(basket, reason)
        # The exit intent must survive a restart, including when cancelling entry orders.
        atomic_json(root / FILE, baskets)
        credentials = _live_credentials(basket)
        _entry_complete(basket, credentials, now)
        _live_exit(root, baskets, basket, credentials, now, force=force)


def enter_ce_pe_basket(underlying, expiry, ce_strike, pe_strike, lots=1, product_type='INTRADAY',
                       order_type='MARKET', ce_limit_price=None, pe_limit_price=None,
                       target_profit_inr=500.0, max_loss_inr=500.0, trailing_lock_trigger_inr=None,
                       trailing_lock_floor_inr=None, include_charges_buffer=False, mode='PAPER', *,
                       ce_order_type=None, pe_order_type=None, live_confirmed=False,
                       root=None, lake_root=manual.LAKE, master_path=None, quotes=None):
    """Validate the entire ticket before opening either leg."""
    expiry = date.fromisoformat(str(expiry)).isoformat()
    lots = manual._integer(lots)
    target = manual._price(target_profit_inr)
    loss = 0 if max_loss_inr == 0 else manual._price(max_loss_inr)
    trigger = manual._price(trailing_lock_trigger_inr)
    floor = 0 if trailing_lock_floor_inr == 0 else manual._price(trailing_lock_floor_inr)
    if not lots or not target or loss is None or expiry < manual._today():
        raise ValueError('Choose an unexpired option pair, positive lots and target, and a nonnegative max loss.')
    if (trailing_lock_trigger_inr is not None or trailing_lock_floor_inr is not None) and (
            trigger is None or floor is None or not floor < trigger):
        raise ValueError('The trailing lock requires 0 ≤ floor < trigger.')
    if mode not in ('PAPER', 'LIVE') or product_type not in ('INTRADAY', 'MARGIN'):
        raise ValueError('Choose a valid execution mode and product.')
    credentials = manual._credentials_for_live(live_confirmed) if mode == 'LIVE' else None
    legs = {}
    for side, strike, kind, limit in (
            ('PE', pe_strike, pe_order_type or order_type, pe_limit_price),
            ('CE', ce_strike, ce_order_type or order_type, ce_limit_price)):
        contract = manual.resolve_option_contract(underlying, expiry, strike, side, master_path, lake_root=lake_root)
        price = manual._price(limit) if kind == 'LIMIT' else 0
        if not contract or kind not in ('MARKET', 'LIMIT') or price is None:
            raise ValueError(f'Choose a valid {side} contract and a positive limit price for LIMIT orders.')
        legs[side] = dict(contract, product=product_type, order_type=kind, limit_price=price, exit_orders=[])
    if _key(legs['PE']) == _key(legs['CE']):
        raise ValueError('CE and PE must resolve to distinct contracts.')

    root = _root(root, lake_root)
    quotes = fetch_basket_quotes(legs.values(), live=mode == 'LIVE') if quotes is None else quotes
    now = time.time()
    for leg in legs.values():
        ltp = manual._price(quotes.get(_key(leg)))
        if ltp is None:
            raise ValueError('Both legs need current option quotes before entry.')
        if mode == 'PAPER' and leg['order_type'] == 'LIMIT' and ltp > leg['limit_price']:
            raise ValueError('Both PAPER legs must be immediately fillable at their limits.')
        quantity = leg['lot_size'] * lots
        leg['entry_order'] = (manual.new_live_order('basket', quantity) if credentials else
                              manual._filled_order(quantity, ltp))
        manual._fill_status(leg)
    basket = dict(id=uuid4().hex, legs=legs, mode=mode, product=product_type, underlying=underlying.upper(),
                  expiry=expiry, lots=lots, target_profit_inr=target, max_loss_inr=loss,
                  trailing_lock_trigger_inr=trigger, trailing_lock_floor_inr=floor, trailing_armed=False,
                  include_charges_buffer=bool(include_charges_buffer), opened_at=_stamp(now),
                  status='ENTRY_PENDING' if credentials else 'ACTIVE', exit_reason=None)
    with _writer(root):
        baskets = _read(root)
        if credentials:
            basket['client_id'] = credentials[0]
            keys = {_key(leg) for leg in legs.values()}
            if any(other.get('client_id') == credentials[0] and other['status'] not in DONE and
                   other['product'] == product_type and
                   any(_key(leg) in keys for leg in other['legs'].values()) for other in baskets):
                raise ValueError('An open LIVE basket already uses one of these contracts and this product.')
        baskets.append(basket)
        if credentials:
            _submit_pair(root, baskets, basket, [(side, leg['entry_order']) for side, leg in legs.items()],
                         'BUY', credentials)
            _entry_complete(basket, credentials, now)
            if basket.get('exit_reason'):
                _live_exit(root, baskets, basket, credentials, now)
        atomic_json(root / FILE, baskets)
    return basket


def close_basket(basket_id, reason='MANUAL_EXIT', *, root=None, quotes=None, live_confirmed=False):
    root = _root(root)
    with _writer(root):
        baskets = _read(root)
        basket = next((item for item in baskets if item['id'] == basket_id), None)
        if basket is None:
            raise ValueError('Basket not found.')
        if basket['status'] in DONE:
            return basket
        if basket['mode'] == 'LIVE' and not live_confirmed:
            raise ValueError('Confirm Live Real-Money Orders before squaring off a LIVE basket.')
        if basket['mode'] == 'PAPER' and quotes is None:
            quotes = fetch_basket_quotes(basket['legs'].values())
        _close(root, baskets, basket, _prices(basket, quotes or {}), reason, time.time(), force=True)
        atomic_json(root / FILE, baskets)
        return basket


def _reason(basket, mtm):
    if mtm is None:
        return None
    if mtm >= basket['target_profit_inr']:
        return 'TARGET_PROFIT_HIT'
    if basket['max_loss_inr'] > 0 and mtm <= -basket['max_loss_inr']:
        return 'MAX_LOSS_HIT'
    if basket['trailing_armed'] and mtm <= basket['trailing_lock_floor_inr']:
        return 'TRAILING_LOCK_HIT'
    trigger = basket['trailing_lock_trigger_inr']
    if trigger is not None and mtm >= trigger:
        basket['trailing_armed'] = True
    return None


def evaluate_and_manage_baskets(root=None, *, quotes=None):
    """Mark both legs from one quote batch and execute any basket-level exit."""
    root = _root(root)
    if not (root / FILE).exists():
        return []
    with _writer(root):
        baskets = _read(root)
        active = [basket for basket in baskets if basket['status'] not in DONE]
        if not active:
            return baskets
        previous = json.dumps(active)
        watching = [leg for basket in active if basket['status'] == 'ACTIVE'
                    for leg in basket['legs'].values()]
        if quotes is None:
            needs_fresh = any(b['mode'] == 'LIVE' and b['status'] == 'ACTIVE' for b in active)
            quotes = fetch_basket_quotes(watching, live=needs_fresh) if watching else {}
        now = time.time()
        _marks[root] = (now, quotes)
        for basket in active:
            prices = _prices(basket, quotes)
            try:
                if basket['mode'] == 'LIVE' and basket['status'] != 'ACTIVE':
                    credentials = _live_credentials(basket)
                    _refresh_live(basket, credentials)
                    _entry_complete(basket, credentials, now)
                    if basket['status'] == 'EXIT_PENDING':
                        _live_exit(root, baskets, basket, credentials, now)
                elif basket['status'] == 'ACTIVE':
                    valuation = _valuation(basket, prices, _stamp(now))
                    reason = _reason(basket, valuation['effective_mtm'])
                    if reason:
                        _close(root, baskets, basket, prices, reason, now)
            except (OSError, ValueError) as exc:
                basket['error'] = str(exc)
        if previous != json.dumps(active):
            atomic_json(root / FILE, baskets)
        return [dict(basket, **_valuation(basket, _prices(basket, quotes), _stamp(now)))
                if basket['status'] not in DONE else basket for basket in baskets]


def _monitor(root, stop, interval):
    while not stop.is_set():
        started = time.monotonic()
        try:
            evaluate_and_manage_baskets(root)
            _monitor_errors.pop(root, None)
        except Exception as exc:
            if root not in _monitor_errors:
                _log.warning('CE-PE basket monitor failed (%s)', type(exc).__name__)
            _monitor_errors[root] = f'Basket monitor could not complete a check ({type(exc).__name__}).'
        stop.wait(max(0, interval - (time.monotonic() - started)))


def start_basket_monitor(root=None, *, interval=POLL_SECONDS):
    root = _root(root)
    if manual._price(interval) is None:
        raise ValueError('Monitor interval must be positive.')
    with _registry_lock:
        running = _monitors.get(root)
        if running and running[0].is_alive():
            return running[0]
        stop = Event()
        thread = Thread(target=_monitor, args=(root, stop, float(interval)),
                        name='ce-pe-basket-monitor', daemon=True)
        _monitors[root] = (thread, stop)
        thread.start()
        return thread


def stop_basket_monitor(root=None, *, timeout=10):
    root = _root(root)
    with _registry_lock:
        running = _monitors.get(root)
        if not running:
            return True
        thread, stop = running
        stop.set()
    thread.join(timeout)
    with _registry_lock:
        if not thread.is_alive() and _monitors.get(root) is running:
            _monitors.pop(root, None)
            _marks.pop(root, None)
            _monitor_errors.pop(root, None)
    return not thread.is_alive()


def basket_monitor_status(root=None):
    root = _root(root)
    running = _monitors.get(root)
    return bool(running and running[0].is_alive() and not running[1].is_set()), _monitor_errors.get(root)
