"""Paired option entries, combined P&L and a server-side square-off monitor."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
from pathlib import Path
import re
from threading import Event, Lock, Thread
import time
from uuid import UUID, uuid4

import pandas as pd

from quant_lake import rolling_moneyness
import quant_manual_options as manual
from quant_publication import _json as atomic_json, assert_publication_ready, publication_lock, recover_publication
from quant_worker_state import (QUOTE_MAX_AGE, account_tag, is_fresh, read_worker_health, worker_health_issue,
                                worker_lock, worker_marks)

FILE = manual.EQUITY_LEDGER.baskets
SIDES = ('PE', 'CE')
DONE = {'CLOSED', 'FAILED'}
ENTRY_FILL_GRACE = 15
EXIT_RETRY_DELAY = 5
EXIT_ATTEMPTS = manual.MAX_AUTO_ATTEMPTS
EXIT_PENDING_TIMEOUT = manual.EXIT_PENDING_TIMEOUT
EQUITY_EOD_EXIT_TIME = manual.EQUITY_EOD_EXIT_TIME
MCX_EOD_EXIT_TIME = manual.MCX_EOD_EXIT_TIME
POLL_SECONDS = 1.0
_registry_lock = Lock()
_monitors = {}
_marks = {}


def _root(root, lake_root=manual.LAKE):
    return Path(root if root is not None else Path(lake_root) / 'paper_trades').resolve()


@contextmanager
def _writer(root, ledger):
    with publication_lock(root, ledger.basket_namespace):
        yield


def _read(root, ledger=manual.EQUITY_LEDGER):
    try:
        baskets = json.loads((root / ledger.baskets).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    if not isinstance(baskets, list) or any(not isinstance(row, dict) or 'legs' not in row for row in baskets):
        raise ValueError('Invalid CE-PE basket ledger.')
    return baskets


def _snapshot(root, ledger):
    return _read(root, ledger)


def _key(leg):
    return leg['exchange_segment'], leg['security_id']


def fetch_basket_quotes(contracts, *, live=False):
    keys = [_key(contract) for contract in contracts]
    return manual.fetch_market_ltps(keys, fresh_only=True) if live else manual.fetch_market_ltps(keys)


def _prices(basket, quotes):
    return {side: manual._price(quotes.get(_key(leg))) for side, leg in basket['legs'].items()}


def _stamp(now):
    return datetime.fromtimestamp(now, manual.IST).isoformat(timespec='seconds')


def _eod_time(basket):
    default = (MCX_EOD_EXIT_TIME if any(leg['exchange_segment'] == 'MCX_COMM' for leg in basket['legs'].values())
               else EQUITY_EOD_EXIT_TIME)
    return basket.get('eod_exit_time', default)


def _eod_due(basket, now):
    opened = datetime.fromisoformat(basket['opened_at'])
    hour, minute = divmod(_clock_minute(_eod_time(basket)), 60)
    deadline = opened.replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=manual.IST)
    return now >= deadline.timestamp()


def _valuation(basket, prices, at):
    values = {}
    estimated = 0.0
    for side, leg in basket['legs'].items():
        ltp = prices.get(side)
        remaining = leg['quantity']
        bought = leg['entry_order']['filled_qty']
        entry = leg['entry_price']
        pnl = None
        if bought and not leg.get('external_closed_qty') and (ltp is not None or not remaining):
            pnl = round(leg['realized_pnl'] + ((ltp - entry) * manual.pnl_units(leg, remaining) if remaining else 0), 2)
            if basket['include_charges_buffer']:
                sell_value = sum(order['filled_qty'] * (order.get('fill_price') or 0)
                                 for order in leg['exit_orders'])
                liquidation = (sell_value + (ltp or 0) * remaining) / bought
                exit_count = sum(bool(order['filled_qty']) for order in leg['exit_orders']) + bool(remaining)
                estimated += manual.estimate_option_charges(
                    leg, entry, liquidation, bought, at[:10], extra_exits=max(exit_count - 1, 0))
        if not bought and basket['status'] in DONE:
            pnl = 0.0
        values[side] = {'ltp': ltp, 'pnl': pnl}
    complete = all(values[side]['pnl'] is not None for side in SIDES)
    gross = round(sum(value['pnl'] for value in values.values()), 2) if complete else None
    charges = round(estimated, 2) if complete else None
    net = round(gross - charges, 2) if complete else None
    return dict(leg_marks=values, gross_mtm=gross, estimated_charges=charges, net_mtm=net,
                effective_mtm=net, checked_at=at if any(ltp is not None for ltp in prices.values()) else None)


def load_baskets(root=None, *, quotes=None, ledger=manual.EQUITY_LEDGER):
    """Return durable basket state with the latest marks from this server process."""
    root = _root(root)
    baskets = _snapshot(root, ledger)
    if quotes is None:
        now = time.time()
        local = _marks.get((root, ledger))
        acquired_at, prices = local if local is not None else worker_marks(root, ledger.baskets, now)
        if not is_fresh(acquired_at, now, QUOTE_MAX_AGE):
            prices = {}
    else:
        acquired_at, prices = time.time(), quotes
    for basket in baskets:
        basket.setdefault('eod_exit_time', _eod_time(basket))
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


def _fill_leg(leg):
    manual._fill_status(leg)
    if leg.get('external_closed_qty') and not leg['quantity'] and not manual._open_order(leg):
        leg['status'] = 'EXTERNALLY CLOSED'


def _submit_pair(path, baskets, basket, orders, side, credentials):
    client, token = credentials
    work = []
    for option_type, order in orders:
        leg = basket['legs'][option_type]
        kind = leg['order_type'] if side == 'BUY' else 'MARKET'
        price = leg['limit_price'] if kind == 'LIMIT' else 0
        order['request'] = manual.live_order_payload(order, leg, side, kind, price, client)
        work.append(order)
    # Write both correlation IDs before either request. No blind retries after a timeout.
    atomic_json(path, baskets)
    auth_rejected = False
    with ThreadPoolExecutor(max_workers=len(work), thread_name_prefix='dhan-basket-order') as pool:
        responses = {pool.submit(manual._request, 'POST', '/orders', client, token, order['request']): order
                     for order in work}
        for response in as_completed(responses):
            code, body = response.result()
            manual.apply_live_submission(responses[response], code, body)
            auth_rejected |= manual._auth_rejected(code, body)
            for leg in basket['legs'].values():
                _fill_leg(leg)
            atomic_json(path, baskets)
    if auth_rejected:
        manual._refresh_token(client, token)


def _refresh_live(root, baskets, basket, credentials, now, ledger):
    def persist():
        for leg in basket['legs'].values():
            _fill_leg(leg)
        atomic_json(root / ledger.baskets, baskets)

    for leg in basket['legs'].values():
        if leg['entry_order']['status'] not in manual.TERMINAL:
            manual._refresh_order(leg['entry_order'], credentials)
        for order in leg['exit_orders']:
            if order['status'] not in manual.TERMINAL:
                manual._recover_pending_exit(order, credentials, now, persist, lambda *event: None)
        _fill_leg(leg)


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
            path = manual.live_order_path(order)
            code, body = manual._request('DELETE', path, client, token)
            manual.record_broker_failure(order, 'DELETE', path, code, body)
            order['cancel_attempted_at'] = now
    if any(order['status'] not in manual.TERMINAL for order in entries):
        basket['error'] = 'Waiting for Dhan to confirm both entry orders before unwinding.'


def _verify_live_quantities(root, baskets, legs, credentials, now, ledger):
    client = credentials[0]
    rows = manual._broker_positions(credentials)
    tracked = [leg for other in baskets if other.get('client_id') == client
               for leg in other['legs'].values()]
    tracked.extend(p for p in manual._read_positions(root, ledger) if p.get('client_id') == client)
    for leg in legs:
        leg.pop('quantity_error', None)
        try:
            if not manual.reconcile_live_quantity(leg, tracked, rows, credentials, now):
                leg['quantity_error'] = leg['reconciliation_detail']
        except ValueError as exc:
            leg['quantity_error'] = str(exc)
        _fill_leg(leg)


def _pending_exit(leg):
    return next((order for order in leg['exit_orders'] if order['status'] not in manual.TERMINAL), None)


def broker_failure_text(basket):
    return ' / '.join(f'{side} {details}' for side, leg in basket['legs'].items()
                      if (details := manual.position_failure_text(leg)))


def _exit_messages(basket, now):
    messages = []
    for side, leg in basket['legs'].items():
        orders = leg['exit_orders']
        pending = _pending_exit(leg)
        message = leg.get('quantity_error')
        if pending:
            manual._exit_deadlines(pending, now)
            identified = pending.get('id')
            reference = identified or pending.get('correlation_id', 'unidentified order')
            state = f"is {pending['status']}" if identified else 'has an unknown POST outcome'
            message = pending.get('recovery_alert') or f'SELL {reference} {state}.'
            if not pending.get('recovery_alert') and now >= pending['pending_deadline_at']:
                message += ' Waiting for broker reconciliation before any replacement.'
        elif leg['quantity'] and orders and orders[-1].get('recovery_alert'):
            message = orders[-1]['recovery_alert']
        elif leg['quantity'] and len(orders) >= EXIT_ATTEMPTS:
            message = (f"{message} " if message else '') + (
                f"{manual.RECOVERY_EXHAUSTED}: {leg['quantity']} remain after {len(orders)} SELL attempts.")
        elif leg['quantity'] and orders and not message:
            last = orders[-1]
            broker_failure = manual.broker_failure_text(last)
            detail = f' ({broker_failure})' if broker_failure else ''
            message = f"SELL {last['status']}{detail}. Open qty {leg['quantity']}. Automatic retry scheduled."
        if message:
            messages.append(f'{side} {message}')
    return messages


def _live_exit(root, baskets, basket, credentials, now, ledger, *, force=False):
    legs = basket['legs']
    if any(leg['entry_order']['status'] not in manual.TERMINAL for leg in legs.values()):
        return
    ready = [(side, leg) for side, leg in legs.items() if leg['quantity'] and not _pending_exit(leg)
             and (force or not any(order.get('recovery_alert') for order in leg['exit_orders'][-1:]))
             and (force or now >= leg.get('next_exit_check', basket.get('next_exit_check', 0)))]
    if ready:
        for _, leg in ready:
            leg['next_exit_check'] = now + EXIT_RETRY_DELAY
        try:
            with publication_lock(root, ledger.manual_namespace):
                recover_publication(root, ledger.manual_namespace, _locked=True)
                _verify_live_quantities(root, baskets, [leg for _, leg in ready], credentials, now, ledger)
                orders = []
                submitted_at = time.time()
                for side, leg in ready:
                    if (not leg['quantity'] or leg.get('quantity_error')
                            or (not force and len(leg['exit_orders']) >= EXIT_ATTEMPTS)):
                        continue
                    previous = leg['exit_orders'][-1] if leg['exit_orders'] else {}
                    recovery = bool(previous.get('recovery_retry') or previous.get('recovery_attempt'))
                    if recovery and not force and submitted_at >= previous['reconciliation_deadline_at']:
                        previous['recovery_alert'] = f'{manual.RECOVERY_EXHAUSTED}: SELL replacement deadline elapsed.'
                        continue
                    if recovery and manual.unresolved_contract_order(leg, credentials):
                        manual._unproven_quantity(leg, 'Dhan reports a competing unresolved order for this contract.')
                        leg['quantity_error'] = leg['reconciliation_detail']
                        continue
                    order = manual.new_live_order('basket', leg['quantity'])
                    manual._exit_deadlines(order, submitted_at)
                    order['recovery_attempt'] = recovery
                    leg['next_exit_check'] = submitted_at + EXIT_RETRY_DELAY
                    leg['exit_orders'].append(order)
                    orders.append((side, order))
                if orders:
                    with manual.live_submission_lock(root):
                        _submit_pair(root / ledger.baskets, baskets, basket, orders, 'SELL', credentials)
        except (OSError, ValueError) as exc:
            for _, leg in ready:
                if leg['quantity']:
                    leg['quantity_error'] = str(exc)
    if not any(leg['quantity'] or _pending_exit(leg) for leg in legs.values()):
        _finish(basket, now)
    else:
        basket['error'] = ' '.join(_exit_messages(basket, now)) or None


def _paper_exit(basket, prices, now):
    if any(prices[side] is None for side in SIDES):
        raise ValueError('A current quote is required for both PAPER legs before square-off.')
    for side, leg in basket['legs'].items():
        leg['exit_orders'].append(manual._filled_order(leg['quantity'], prices[side]))
        manual._fill_status(leg)
    _finish(basket, now)


def _close(root, baskets, basket, prices, reason, now, ledger, *, force=False):
    if basket['mode'] == 'PAPER':
        basket['exit_reason'] = basket.get('exit_reason') or reason
        _paper_exit(basket, prices, now)
    else:
        _request_exit(basket, reason)
        # The exit intent must survive a restart, including when cancelling entry orders.
        atomic_json(root / ledger.baskets, baskets)
        credentials = _live_credentials(basket)
        _entry_complete(basket, credentials, now)
        _live_exit(root, baskets, basket, credentials, now, ledger, force=force)


def enter_ce_pe_basket(underlying, expiry, ce_strike, pe_strike, lots=1, product_type='INTRADAY',
                       order_type='MARKET', ce_limit_price=None, pe_limit_price=None,
                       target_profit_inr=500.0, max_loss_inr=500.0, trailing_lock_trigger_inr=None,
                       trailing_lock_floor_inr=None, include_charges_buffer=False, mode='PAPER', *,
                       ce_order_type=None, pe_order_type=None, live_confirmed=False,
                       root=None, lake_root=manual.LAKE, master_path=None, quotes=None,
                       ledger=manual.EQUITY_LEDGER, resolve_contract=None, eod_exit_time=None, intent_id=None):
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
    if eod_exit_time is not None:
        _clock_minute(eod_exit_time)
        eod_exit_time = str(eod_exit_time)
    credentials = manual._credentials_for_live(live_confirmed) if mode == 'LIVE' else None
    resolve_contract = resolve_contract or manual.resolve_option_contract
    legs = {}
    for side, strike, kind, limit in (
            ('PE', pe_strike, pe_order_type or order_type, pe_limit_price),
            ('CE', ce_strike, ce_order_type or order_type, ce_limit_price)):
        contract = resolve_contract(underlying, expiry, strike, side, master_path, lake_root=lake_root)
        price = manual._price(limit) if kind == 'LIMIT' else 0
        if (not contract or contract['exchange_segment'] not in ledger.segments
                or kind not in ('MARKET', 'LIMIT') or price is None):
            raise ValueError(f'Choose a valid {side} contract and a positive limit price for LIMIT orders.')
        if contract['exchange_segment'] == 'MCX_COMM' and not manual._price(contract.get('pnl_multiplier')):
            raise ValueError(f'A verified MCX premium multiplier is required for the {side} contract.')
        legs[side] = dict(contract, product=product_type, order_type=kind, limit_price=price, exit_orders=[])
    if _key(legs['PE']) == _key(legs['CE']):
        raise ValueError('CE and PE must resolve to distinct contracts.')

    root = _root(root, lake_root)
    basket_id = UUID(str(intent_id)).hex if intent_id is not None else uuid4().hex
    # A repeated UI intent can return the recorded submission even when fresh
    # quotes are no longer available.
    if intent_id is not None:
        existing = next((item for item in _snapshot(root, ledger) if item['id'] == basket_id), None)
        if existing is not None:
            return _replay_intent(existing, mode, credentials)
    if mode == 'PAPER' and quotes is None:
        quotes = fetch_basket_quotes(legs.values())
    now = time.time()
    for leg in legs.values():
        quantity = leg['lot_size'] * lots
        if credentials:
            leg['entry_order'] = manual.new_live_order('basket', quantity)
        else:
            ltp = manual._price(quotes.get(_key(leg)))
            if ltp is None:
                raise ValueError('Both legs need current option quotes before entry.')
            if leg['order_type'] == 'LIMIT' and ltp > leg['limit_price']:
                raise ValueError('Both PAPER legs must be immediately fillable at their limits.')
            leg['entry_order'] = manual._filled_order(quantity, ltp)
        manual._fill_status(leg)
    basket = dict(id=basket_id, legs=legs, mode=mode, product=product_type, underlying=underlying.upper(),
                  expiry=expiry, lots=lots, target_profit_inr=target, max_loss_inr=loss,
                  trailing_lock_trigger_inr=trigger, trailing_lock_floor_inr=floor, trailing_armed=False,
                  include_charges_buffer=bool(include_charges_buffer), opened_at=_stamp(now),
                  status='ENTRY_PENDING' if credentials else 'ACTIVE', exit_reason=None)
    basket['eod_exit_time'] = eod_exit_time if eod_exit_time is not None else _eod_time(basket)
    with _writer(root, ledger):
        baskets = _read(root, ledger)
        if intent_id is not None:
            existing = next((item for item in baskets if item['id'] == basket_id), None)
            if existing is not None:
                return _replay_intent(existing, mode, credentials)
        if credentials:
            basket['client_id'] = credentials[0]
            keys = {_key(leg) for leg in legs.values()}
            with publication_lock(root, ledger.manual_namespace), manual.live_submission_lock(root):
                recover_publication(root, ledger.manual_namespace, _locked=True)
                manual.require_live_entry(root, credentials, legs.values(), basket['eod_exit_time'])
                if any(other.get('client_id') == credentials[0] and other['status'] not in DONE and
                       other['product'] == product_type and
                       any(_key(leg) in keys for leg in other['legs'].values()) for other in baskets):
                    raise ValueError('An open LIVE basket already uses one of these contracts and this product.')
                baskets.append(basket)
                _submit_pair(root / ledger.baskets, baskets, basket,
                             [(side, leg['entry_order']) for side, leg in legs.items()], 'BUY', credentials)
            _entry_complete(basket, credentials, now)
            if basket.get('exit_reason'):
                _live_exit(root, baskets, basket, credentials, now, ledger)
        else:
            baskets.append(basket)
        atomic_json(root / ledger.baskets, baskets)
    return basket


def _replay_intent(existing, mode, credentials):
    if existing['mode'] != mode or existing.get('client_id') != (credentials[0] if credentials else None):
        raise ValueError('This basket intent belongs to a different trading session.')
    return existing


def close_basket(basket_id, reason='MANUAL_EXIT', *, root=None, quotes=None, live_confirmed=False,
                 ledger=manual.EQUITY_LEDGER):
    root = _root(root)
    with _writer(root, ledger):
        baskets = _read(root, ledger)
        basket = next((item for item in baskets if item['id'] == basket_id), None)
        if basket is None:
            raise ValueError('Basket not found.')
        if basket['status'] in DONE:
            return basket
        if basket['mode'] == 'LIVE' and not live_confirmed:
            raise ValueError('Confirm Live Real-Money Orders before squaring off a LIVE basket.')
        if basket['mode'] == 'PAPER' and quotes is None:
            quotes = fetch_basket_quotes(basket['legs'].values())
        _close(root, baskets, basket, _prices(basket, quotes or {}), reason, time.time(), ledger, force=True)
        atomic_json(root / ledger.baskets, baskets)
        return basket


def _reason(basket, *, gross_mtm, net_mtm, flat_during_grace=False):
    if gross_mtm is None or net_mtm is None:
        return None
    if net_mtm >= basket['target_profit_inr']:
        return 'TARGET_PROFIT_HIT'
    if basket['max_loss_inr'] > 0 and gross_mtm <= -basket['max_loss_inr'] and not flat_during_grace:
        return 'MAX_LOSS_HIT'
    if basket['trailing_armed'] and net_mtm <= basket['trailing_lock_floor_inr']:
        return 'TRAILING_LOCK_HIT'
    trigger = basket['trailing_lock_trigger_inr']
    if trigger is not None and net_mtm >= trigger:
        basket['trailing_armed'] = True
    return None


def _reconcile_active(root, baskets, basket, now, ledger):
    if now < basket.get('next_position_check', 0):
        return False
    basket['next_position_check'] = now + EXIT_RETRY_DELAY
    legs = [leg for leg in basket['legs'].values() if leg['quantity']]
    try:
        credentials = _live_credentials(basket)
        with publication_lock(root, ledger.manual_namespace):
            recover_publication(root, ledger.manual_namespace, _locked=True)
            _verify_live_quantities(root, baskets, legs, credentials, now, ledger)
    except (OSError, ValueError) as exc:
        basket['error'] = str(exc)
    else:
        basket['error'] = ' '.join(_exit_messages(basket, now)) or None
    return any(leg.get('external_closed_qty') for leg in basket['legs'].values())


def evaluate_and_manage_baskets(root=None, *, quotes=None, ledger=manual.EQUITY_LEDGER):
    """Mark both legs from one quote batch and execute any basket-level exit."""
    root = _root(root)
    if not (root / ledger.baskets).exists():
        return []
    with _writer(root, ledger):
        baskets = _read(root, ledger)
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
        _marks[root, ledger] = (now, quotes)
        for basket in active:
            basket.setdefault('eod_exit_time', _eod_time(basket))
            prices = _prices(basket, quotes)
            try:
                if basket['mode'] == 'LIVE' and basket['status'] != 'ACTIVE':
                    credentials = _live_credentials(basket)
                    _refresh_live(root, baskets, basket, credentials, now, ledger)
                    if not basket.get('exit_reason') and _eod_due(basket, now):
                        _request_exit(basket, 'EOD_EXIT')
                    _entry_complete(basket, credentials, now)
                    if basket['status'] == 'EXIT_PENDING':
                        _live_exit(root, baskets, basket, credentials, now, ledger)
                elif basket['status'] == 'ACTIVE':
                    reason = basket.get('exit_reason')
                    if not reason and _eod_due(basket, now):
                        reason = 'EOD_EXIT'
                    if not reason and basket['mode'] == 'LIVE' and _reconcile_active(root, baskets, basket, now, ledger):
                        reason = 'EXTERNAL_POSITION_DRIFT'
                    valuation = _valuation(basket, prices, _stamp(now))
                    flat = all(prices[side] == leg['entry_price'] for side, leg in basket['legs'].items())
                    in_grace = flat and any(manual.in_entry_grace(leg, now) for leg in basket['legs'].values())
                    reason = reason or _reason(basket, gross_mtm=valuation['gross_mtm'], net_mtm=valuation['net_mtm'],
                                               flat_during_grace=in_grace)
                    if reason:
                        if basket['mode'] == 'PAPER' and reason == 'EOD_EXIT':
                            basket['exit_reason'] = reason
                        _close(root, baskets, basket, prices, reason, now, ledger)
            except (OSError, ValueError) as exc:
                basket['error'] = str(exc)
        if previous != json.dumps(active):
            atomic_json(root / ledger.baskets, baskets)
        return [dict(basket, **_valuation(basket, _prices(basket, quotes), _stamp(now)))
                if basket['status'] not in DONE else basket for basket in baskets]


def _shared_watch_quotes(root):
    from quant_mcx_options import MCX_LEDGER, fetch_mcx_market_ltps, mcx_open_quote_keys

    equity_positions = manual.load_manual_positions(root)
    equity_manual = {_key(position) for position in equity_positions if manual._is_watched(position)}
    equity_baskets = [item for item in _snapshot(root, manual.EQUITY_LEDGER) if item['status'] == 'ACTIVE']
    equity_legs = {_key(leg) for item in equity_baskets for leg in item['legs'].values()}
    mcx_positions = (manual.load_manual_positions(root, ledger=MCX_LEDGER)
                     if (root / MCX_LEDGER.positions).is_file() else [])
    mcx_baskets = _snapshot(root, MCX_LEDGER)
    mcx_keys = mcx_open_quote_keys(mcx_positions, mcx_baskets)
    active_mcx_baskets = [item for item in mcx_baskets if item['status'] == 'ACTIVE']
    mcx_watched = active_mcx_baskets or any(manual._is_watched(position) for position in mcx_positions)
    shared_equity = equity_manual and equity_legs
    if not (mcx_watched or shared_equity or (mcx_keys and (equity_manual or equity_legs))):
        return None
    keys = equity_manual | equity_legs | mcx_keys
    fresh_only = (any(item['mode'] == 'LIVE' for item in equity_baskets + active_mcx_baskets) or
                  any(p['mode'] == 'LIVE' and manual._is_watched(p) for p in equity_positions + mcx_positions))
    if mcx_keys:
        return fetch_mcx_market_ltps(keys, fresh_only=fresh_only)
    return manual.fetch_market_ltps(keys, fresh_only=True) if fresh_only else manual.fetch_market_ltps(keys)


def run_risk_cycle(root):
    """Run the existing equity and MCX reconciliation paths once."""
    from quant_mcx_options import MCX_LEDGER, evaluate_and_manage_mcx_baskets, evaluate_and_manage_mcx_manual

    quotes = None
    errors = []
    try:
        quotes = _shared_watch_quotes(root)
    except Exception as exc:
        errors.append(f'Shared option quote check failed ({type(exc).__name__}).')
    checks = [('Equity baskets', evaluate_and_manage_baskets),
              ('Equity manual options', manual.evaluate_and_manage_manual_positions)]
    if (root / MCX_LEDGER.baskets).is_file():
        checks.append(('MCX baskets', evaluate_and_manage_mcx_baskets))
    if (root / MCX_LEDGER.positions).is_file():
        checks.append(('MCX manual options', evaluate_and_manage_mcx_manual))
    for name, evaluate in checks:
        try:
            if quotes is None:
                evaluate(root)
            else:
                evaluate(root, quotes=quotes)
        except Exception as exc:
            errors.append(f'{name} reconciliation failed ({type(exc).__name__}).')
    return errors


def _embedded_monitor(ownership, root, stop, interval):
    from quant_worker import run_owned_worker

    with ownership:
        run_owned_worker(root, stop, interval=interval, mode='embedded')


def start_basket_monitor(root=None, *, interval=POLL_SECONDS):
    root = _root(root)
    if manual._price(interval) is None:
        raise ValueError('Monitor interval must be positive.')
    with _registry_lock:
        running = _monitors.get(root)
        if running and running[0].is_alive():
            return running[0]
        stop = Event()
        with ExitStack() as lock:
            lock.enter_context(worker_lock(root))
            ownership = lock.pop_all()
            thread = Thread(target=_embedded_monitor, args=(ownership, root, stop, float(interval)),
                            name='auto-square-off-monitor', daemon=True)
            try:
                thread.start()
            except BaseException:
                ownership.close()
                raise
            _monitors[root] = (thread, stop)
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
            for book in [key for key in _marks if key[0] == root]:
                _marks.pop(book, None)
            for book in [key for key in manual._watch_marks if key[0] == root]:
                manual._watch_marks.pop(book, None)
    return not thread.is_alive()


def basket_monitor_status(root=None):
    root = _root(root)
    health = read_worker_health(root)
    return bool(health and health.get('state') == 'running'), worker_health_issue(root, health)


def basket_monitor_heartbeat(root=None):
    health = read_worker_health(_root(root))
    heartbeat = health.get('heartbeat_at') if health else None
    return heartbeat if is_fresh(heartbeat, heartbeat, 0) else None


def worker_telemetry(root, client, now):
    """Collect the marks and exposure issues observed by the execution process."""
    from quant_mcx_options import MCX_LEDGER

    root = _root(root)
    errors, marks, manual_errors = [], {}, {}
    required = missing = 0

    def capture(book, observed, prices, required_keys, label):
        nonlocal required, missing
        fresh = is_fresh(observed, now, QUOTE_MAX_AGE)
        required += len(required_keys)
        gaps = sum(not fresh or manual._price(prices.get(key)) is None for key in required_keys)
        missing += gaps
        if gaps:
            errors.append(f'{label} has missing or stale quotes.')
        if fresh and prices:
            marks[book] = {'observed_at': observed,
                           'prices': [[segment, str(sid), normalized] for (segment, sid), price in prices.items()
                                      if (normalized := manual._price(price)) is not None]}

    try:
        if client and (issue := manual._account_ledger_issue(root, client)):
            errors.append(issue)
        for ledger in (manual.EQUITY_LEDGER, MCX_LEDGER):
            baskets = [item for item in _snapshot(root, ledger) if client and item.get('client_id') == client
                       and item['status'] == 'ACTIVE']
            basket_keys = {_key(leg) for item in baskets for leg in item['legs'].values()}
            observed, prices = _marks.get((root, ledger), (0, {}))
            capture(ledger.baskets, observed, prices, basket_keys, 'An active LIVE basket')
            positions, _ = manual._snapshot(root, ledger, with_orders=False)
            watched = [p for p in positions if client and p.get('client_id') == client and manual._is_watched(p)]
            for position in positions:
                if issue := manual._watch_errors.get((root, position['id'])):
                    manual_errors[position['id']] = issue
                    if client and position.get('client_id') == client and position['status'] in (
                            'OPEN', 'ENTRY PENDING', 'EXIT PENDING'):
                        errors.append(issue)
            acquired, prices = manual._watch_marks.get((root, ledger), (None, {}))
            observed = now - (time.monotonic() - acquired) if acquired is not None else 0
            capture(ledger.positions, observed, prices, {_key(p) for p in watched}, 'A watched LIVE manual position')
    except (OSError, ValueError, KeyError, TypeError):
        errors.append('The LIVE ledger could not be verified.')
    freshness = {'status': 'degraded' if missing else 'fresh' if required else 'idle',
                 'required': required, 'missing': missing}
    return {'active_errors': list(dict.fromkeys(errors)), 'marks': marks,
            'manual_errors': manual_errors, 'quote_freshness': freshness}


def live_risk_issue(root, client):
    """Use the independent worker's durable health for the terminal."""
    root = _root(root)
    now = time.time()
    if issue := manual.watcher_issue(root, now):
        return issue
    health = read_worker_health(root)
    if health:
        broker = health.get('broker_readiness', {})
        if not isinstance(broker, dict) or broker.get('account') != account_tag(client):
            return 'The risk worker is monitoring a different broker account.'
        if broker.get('status') != 'ready':
            return 'The risk worker could not verify Dhan access.'
        return None
    # In-process callers can still inspect freshly evaluated ledgers.
    return next(iter(worker_telemetry(root, client, now)['active_errors']), None)


_LEDGER_COLUMNS = ('Date', 'CE Strike', 'PE Strike', 'CE Entry', 'CE Exit', 'PE Entry', 'PE Exit',
                   'Exit Time', 'Exit Reason', 'Net P&L (₹)', 'Gross P&L (₹)', 'Est. Charges (₹)', 'Qty per Leg')
_FRONT_STREAM = re.compile(r'(CE|PE)_(ATM(?:[+-][1-9][0-9]*)?)_(WEEK|MONTH)1')


def _historical_sources(lake, underlying):
    spot = {}
    options = {'WEEK': {}, 'MONTH': {}}
    for record in lake.manifest['chunks'].values():
        if record['status'] != 'complete':
            continue
        dataset, name = record['dataset'], record['instrument']
        if name == underlying and dataset in ('index_spot_1m', 'spot_1m'):
            spot.setdefault(dataset, []).append(record)
        if dataset == 'options_rolling_1m' and name.startswith(underlying + '_'):
            match = _FRONT_STREAM.fullmatch(name[len(underlying) + 1:])
            if match:
                side, offset, cycle = match.groups()
                options[cycle].setdefault((side, offset), []).append(record)
    preferred = ('MONTH', 'WEEK') if underlying == 'BANKNIFTY' else ('WEEK', 'MONTH')
    cycle = next((kind for kind in preferred if {side for side, _ in options[kind]} == set(SIDES)), None)
    return spot.get('index_spot_1m', spot.get('spot_1m', [])), options[cycle] if cycle else {}, cycle


def _check_generation(lake, generation):
    if assert_publication_ready(lake.root) != generation:
        raise ValueError('The lake changed during the basket query. Run it again.')


def basket_backtest_coverage(underlying, *, lake_root=manual.LAKE):
    from quant_lake import QuantDataLake
    """Find actual shared session dates and offsets from the committed lake."""
    root = Path(lake_root)
    generation = assert_publication_ready(root)
    with QuantDataLake(root) as lake:
        spot, streams, _ = _historical_sources(lake, underlying.upper())
        if not spot or not streams:
            return None
        groups = [spot] + [[record for key, records in streams.items() if key[0] == side for record in records]
                           for side in SIDES]
        common = None
        for records in groups:
            files = [str(root / record['path']) for record in records]
            days = {row[0] for row in lake.db.execute(
                'SELECT DISTINCT timestamp::DATE FROM read_parquet(?, union_by_name=true)', [files]).fetchall()}
            common = days if common is None else common & days
        _check_generation(lake, generation)
    if not common:
        return None
    offsets = {side: sorted(0 if name == 'ATM' else int(name[3:])
                            for stream_side, name in streams if stream_side == side) for side in SIDES}
    return min(common), max(common), offsets


def _history_inputs(underlying, start, end, entry, exit_min, lake_root):
    from quant_lake import QuantDataLake
    from quant_run_data import verify_files
    root = Path(lake_root)
    generation = assert_publication_ready(root)
    with QuantDataLake(root) as lake:
        spot_records, streams, cycle = _historical_sources(lake, underlying)
        if not spot_records or not streams:
            return pd.DataFrame(), {}, cycle
        records = spot_records + [record for group in streams.values() for record in group]
        verify_files(root, [r for r in records if r['start'] < end and r['end'] > start])
        spot = lake.query(underlying, start, end, dataset=spot_records[0]['dataset'])
        data = []
        for (side, offset), group in streams.items():
            frame = lake.query(group[0]['instrument'], start, end, dataset='options_rolling_1m',
                               allow_duplicate_timestamps=True)
            if frame.empty:
                continue
            minute = frame.timestamp.dt.hour * 60 + frame.timestamp.dt.minute
            fields = ['timestamp', 'strike', 'close', 'volume', 'contract_expiry', 'lot_size', 'candle_source']
            frame = frame.reindex(columns=fields).loc[minute.between(entry, exit_min)].copy()
            frame['side'], frame['offset'], frame['minute'] = side, offset, minute
            frame['date'] = frame.timestamp.dt.strftime('%Y-%m-%d')
            data.append(frame)
        _check_generation(lake, generation)
    option_days = dict(tuple(pd.concat(data, ignore_index=True).groupby('date'))) if data else {}
    return spot, option_days, cycle


@lru_cache(maxsize=6)
def _inferred_expiries(underlying, cycle):
    from quant_calendar import expiries, regular_session
    if underlying != 'BANKNIFTY' and cycle == 'WEEK':
        return expiries(underlying)
    if underlying != 'BANKNIFTY':
        dates = expiries(underlying)
        return tuple(day for day, following in zip(dates, (*dates[1:], '2027-01-01')) if day[:7] != following[:7])
    # NSE/FAOP/65336, 67338 and 68747. Use the lake's regular-session holidays.
    result = []
    for year in (2025, 2026):
        for month in range(1, 13):
            next_month = date(year + (month == 12), month % 12 + 1, 1)
            last = next_month - timedelta(days=1)
            weekday = 3 if last < date(2025, 9, 1) else 1
            last -= timedelta(days=(last.weekday() - weekday) % 7)
            while not regular_session(last):
                last -= timedelta(days=1)
            result.append(last.isoformat())
    return tuple(result)


def _historical_qty(underlying, expiry, legs, lots):
    sizes = {manual._integer(leg.lot_size) for leg in legs if not pd.isna(leg.lot_size)}
    if sizes:
        return next(iter(sizes)) * lots if len(sizes) == 1 and None not in sizes else None
    if expiry is None or expiry[:4] not in ('2025', '2026'):
        return None
    if underlying == 'NIFTY':
        size = 25 if expiry == '2025-01-30' else 75 if expiry <= '2025-12-30' else 65
    elif underlying == 'SENSEX':
        size = 10 if expiry in ('2025-01-03', '2025-01-28') else 20
    else:
        # NSE/FAOP/64625, 67372 and 70616 apply by contract expiry.
        size = (15 if expiry[:7] == '2025-01' else 30 if expiry <= '2025-06-26' else
                35 if expiry <= '2025-12-30' else 30)
    return size * lots


def _clock_minute(value):
    if not re.fullmatch(r'[0-9]{2}:[0-9]{2}', str(value)):
        raise ValueError('Entry and exit times must use HH:MM in IST.')
    stamp = datetime.strptime(str(value), '%H:%M')
    return stamp.hour * 60 + stamp.minute


def _option_close(row):
    if isinstance(row.candle_source, str) and row.candle_source in ('synthetic_ffill', 'quarantine_volume_zero'):
        return None
    return manual._price(row.close)


def _recorded_expiry(row):
    return None if pd.isna(row.contract_expiry) else str(pd.Timestamp(row.contract_expiry).date())


def _entry_quotes(rows, day, minute, offsets):
    entries = {}
    for row in rows:
        if row.minute != minute or (row.side, row.offset) not in offsets:
            continue
        price, strike = _option_close(row), manual._price(row.strike)
        expiry = _recorded_expiry(row)
        if price is None or strike is None or (expiry and expiry < day):
            continue
        key = expiry, row.side
        priority = (manual._price(row.volume) or 0, price, strike, manual._integer(row.lot_size) or 0)
        if key not in entries or priority > entries[key][0]:
            entries[key] = priority, row
    return entries


def _session_backtest(day, options, offsets, underlying, expiry_only,
                      inferred_expiry, entry, exit_min, lots, rules, charge_buffer):
    from quant_backtester import fees

    if options is None:
        return None if expiry_only and inferred_expiry and inferred_expiry != day else 'No option candles'
    rows = list(options.itertuples(index=False))
    entries = _entry_quotes(rows, day, entry, offsets)
    paired = {expiry for expiry, side in entries if side == 'CE' and (expiry, 'PE') in entries}
    recorded = min((expiry for expiry in paired if expiry is not None), default=None)
    expiry = recorded or inferred_expiry
    if not paired:
        expiry = min((expiry for expiry, _ in entries if expiry is not None), default=expiry)
    if expiry_only and expiry and expiry != day:
        return None
    if not paired or (expiry_only and expiry is None):
        return 'Missing entry quote'
    legs = {side: entries[recorded, side][1] for side in SIDES}
    qty = _historical_qty(underlying, expiry, legs.values(), lots)
    if qty is None:
        return 'Missing entry quote (lot size unavailable or inconsistent)'

    entry_prices = {side: _option_close(leg) for side, leg in legs.items()}
    strikes = {side: manual._price(leg.strike) for side, leg in legs.items()}
    quotes = {}
    for row in rows:
        if row.minute <= entry or manual._price(row.strike) != strikes[row.side]:
            continue
        if _recorded_expiry(row) != recorded:
            continue
        if (price := _option_close(row)) is not None:
            key = row.minute, row.side
            priority = manual._price(row.volume) or 0, price
            if key not in quotes or priority > quotes[key]:
                quotes[key] = priority
    rules = dict(rules, trailing_armed=False)
    config = manual.option_fee_config(underlying)
    for minute in range(entry + 1, exit_min + 1):
        if any((minute, side) not in quotes for side in SIDES):
            return 'UNRESOLVED_DATA_GAP'
        exits = {side: quotes[minute, side][1] for side in SIDES}
        gross = round(sum(round((exits[side] - entry_prices[side]) * qty, 2) for side in SIDES), 2)
        charges = (round(sum(fees(config, entry_prices[side], exits[side], qty, day)['total_cost']
                             for side in SIDES), 2) if charge_buffer else 0.0)
        net = round(gross - charges, 2)
        reason = _reason(rules, gross_mtm=gross, net_mtm=net)
        if reason or minute == exit_min:
            time_label = f'{minute // 60:02}:{minute % 60:02}'
            return (day, strikes['CE'], strikes['PE'], entry_prices['CE'], exits['CE'], entry_prices['PE'],
                    exits['PE'], time_label, reason or 'EOD_EXIT', net, gross, charges, qty)


def backtest_ce_pe_basket(underlying, start_date, end_date, entry_time='09:20', exit_time='15:15',
                         ce_strike_offset=0, pe_strike_offset=0, lots=1, target_profit_inr=500.0,
                         max_loss_inr=500.0, trailing_lock_trigger_inr=None, trailing_lock_floor_inr=None,
                         include_charges_buffer=False, expiry_days_only=False, *, lake_root=manual.LAKE):
    """Return summary, ledger, equity_curve and skipped sessions for an inclusive IST date range."""
    underlying = underlying.upper()
    start, end = date.fromisoformat(str(start_date)), date.fromisoformat(str(end_date))
    entry, exit_min = _clock_minute(entry_time), _clock_minute(exit_time)
    lots = manual._integer(lots)
    target = manual._price(target_profit_inr)
    loss = 0 if max_loss_inr == 0 else manual._price(max_loss_inr)
    trigger = manual._price(trailing_lock_trigger_inr)
    floor = 0 if trailing_lock_floor_inr == 0 else manual._price(trailing_lock_floor_inr)
    if underlying not in manual.UNDERLYINGS or start > end or entry >= exit_min:
        raise ValueError('Choose a supported underlying and valid date and intraday time ranges.')
    if not lots or not target or loss is None:
        raise ValueError('Enter positive lots and target, and a nonnegative max stop loss.')
    if (trailing_lock_trigger_inr is not None or trailing_lock_floor_inr is not None) and (
            trigger is None or floor is None or not floor < trigger):
        raise ValueError('The trailing lock requires 0 ≤ floor < trigger.')
    offsets = set()
    for side, value in (('CE', ce_strike_offset), ('PE', pe_strike_offset)):
        offset = int(value)
        if offset != value:
            raise ValueError('CE and PE offsets must be integers.')
        offsets.add((side, rolling_moneyness(offset)))
    rules = dict(target_profit_inr=target, max_loss_inr=loss,
                 trailing_lock_trigger_inr=trigger, trailing_lock_floor_inr=floor)
    spot, option_days, cycle = _history_inputs(underlying, start.isoformat(), (end + timedelta(days=1)).isoformat(),
                                               entry, exit_min, lake_root)
    trades, skipped = [], []
    if not spot.empty:
        sessions = spot.timestamp.dt.strftime('%Y-%m-%d')
        calendar = _inferred_expiries(underlying, cycle)
        for day in sorted(sessions.unique()):
            inferred = next((expiry for expiry in calendar if expiry >= day), None) if day >= '2025-01-01' else None
            trade = _session_backtest(day, option_days.get(day), offsets, underlying,
                                      expiry_days_only, inferred, entry, exit_min, lots, rules, include_charges_buffer)
            if isinstance(trade, str):
                skipped.append((day, trade))
            elif trade is not None:
                trades.append(trade)
    ledger = pd.DataFrame(trades, columns=_LEDGER_COLUMNS)
    pnl = pd.Series(ledger['Net P&L (₹)'], dtype=float)
    cumulative = pnl.cumsum().round(2)
    gains, losses = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    counts = ledger['Exit Reason'].value_counts()
    summary = {
        'Total Sessions': len(ledger), 'Target Hits': int(counts.get('TARGET_PROFIT_HIT', 0)),
        'SL Hits': int(counts.get('MAX_LOSS_HIT', 0)), 'EOD Exits': int(counts.get('EOD_EXIT', 0)),
        'Unresolved Data Gaps': sum(reason == 'UNRESOLVED_DATA_GAP' for _, reason in skipped),
        'Trailing Lock Hits': int(counts.get('TRAILING_LOCK_HIT', 0)), 'Skipped Sessions': len(skipped),
        'Win Rate (%)': round(100 * (pnl > 0).mean(), 2) if len(pnl) else None,
        'Gross P&L (₹)': round(float(ledger['Gross P&L (₹)'].sum()), 2),
        'Est. Charges (₹)': round(float(ledger['Est. Charges (₹)'].sum()), 2),
        'Net P&L (₹)': round(float(pnl.sum()), 2),
        'Max Drawdown (₹)': round(float((cumulative.cummax().clip(lower=0) - cumulative).max()), 2) if len(pnl) else 0.0,
        'Profit Factor': round(float(gains / losses), 2) if losses else float('inf') if gains else None,
    }
    return dict(summary=summary, ledger=ledger,
                equity_curve=pd.DataFrame({'Date': ledger['Date'], 'Cumulative P&L (₹)': cumulative}),
                skipped=pd.DataFrame(skipped, columns=['Date', 'Reason']))
