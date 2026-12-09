"""Failure injection for LIVE entry, exit recovery and position attribution."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import socket
from threading import Event
import time
from time import sleep
from uuid import uuid4
from unittest.mock import patch

import pytest

import quant_ce_pe_basket as basket
import quant_manual_options as manual
from quant_dhan_auth import credentials, refresh_access_token
from quant_dhan_http import IPv4Connection
from quant_mcx_options import MCX_LEDGER
from quant_publication import publication_lock


START = datetime(2026, 12, 8, 10, tzinfo=manual.IST)


@pytest.fixture(autouse=True)
def live_environment():
    with patch.object(manual, 'time', wraps=time) as clock, patch.object(basket, 'time', clock), \
            patch.object(basket, 'basket_monitor_status', return_value=(True, None)), \
            patch.object(basket, 'basket_monitor_heartbeat', side_effect=lambda root: manual.time.time()), \
            patch.object(manual, '_broker_order_book', return_value=[]), \
            patch.object(manual, '_fresh_entry_quotes', side_effect=lambda keys: dict.fromkeys(keys, 100)):
        clock.time.return_value = START.timestamp()
        clock.monotonic.side_effect = clock.time
        yield clock


def contract(segment, side='CE'):
    return dict(exchange_segment=segment, option_type=side,
                security_id='100' if side == 'CE' else '101', expiry='2099-12-01',
                lot_size=1, trading_symbol=f'Fixture {side}', strike=24000,
                underlying='GOLDM' if segment == 'MCX_COMM' else 'NIFTY', pnl_multiplier=10)


def test_terminal_manual_rejection_keeps_raw_http_and_oms_fields(tmp_path):
    intent = uuid4()
    rejection = {'orderId': 'entry', 'orderStatus': 'REJECTED', 'omsErrorCode': 'RMS-2',
                 'omsErrorDescription': '  Invalid limit, ₹ 100.50  '}
    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=[(201, {'orderId': 'entry', 'orderStatus': 'PENDING'}),
                                            (200, rejection)]) as send:
        option = contract('NSE_FNO')
        manual.place_manual_option_order(option, mode='LIVE', live_confirmed=True, root=tmp_path, intent_id=intent)
        manual.refresh_manual_orders(tmp_path)
        position = manual.place_manual_option_order(option, mode='LIVE', live_confirmed=True,
                                                     root=tmp_path, intent_id=intent)
    assert send.call_count == 2
    saved, = json.loads((tmp_path / manual.POSITIONS).read_text(encoding='utf-8'))
    order = saved['entry_order']
    assert position['status'] == 'REJECTED'
    assert order['http_status'] == 200
    assert order['errorCode'] == rejection['omsErrorCode']
    assert order['errorMessage'] == rejection['omsErrorDescription']
    assert rejection['omsErrorDescription'] in manual.position_failure_text(saved)


def test_basket_preserves_both_raw_rejections_and_replays_intent(tmp_path):
    intent = uuid4()
    failures = {'100': (403, {'errorCode': 'DH-911', 'errorMessage': 'Invalid source IP'}),
                '101': (400, {'remarks': {'errorCode': 'DH-905', 'errorMessage': 'Bad quantity'}})}
    quotes = {('NSE_FNO', '100'): 100, ('NSE_FNO', '101'): 110}
    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=lambda method, path, client, token, body: failures[body['securityId']]) as send:
        def enter(prices):
            return basket.enter_ce_pe_basket(
                'NIFTY', '2099-12-01', 24000, 24000, mode='LIVE', live_confirmed=True,
                intent_id=intent, root=tmp_path, quotes=prices,
                resolve_contract=lambda name, expiry, strike, side, *args, **kwargs: contract('NSE_FNO', side))

        first = enter(quotes)
        replay = enter({})
    assert first['id'] == replay['id']
    assert send.call_count == 2
    saved, = json.loads((tmp_path / basket.FILE).read_text(encoding='utf-8'))
    assert saved['status'] == 'FAILED'
    assert 'HTTP 403 · DH-911 · Invalid source IP' in basket.broker_failure_text(saved)
    assert 'HTTP 400 · DH-905 · Bad quantity' in basket.broker_failure_text(saved)


@pytest.mark.parametrize(('segment', 'cutoff', 'ledger'), [
    ('NSE_FNO', (15, 15), manual.EQUITY_LEDGER), ('MCX_COMM', (23, 15), MCX_LEDGER),
])
def test_concurrent_eod_keeps_one_unconfirmed_sell(tmp_path, segment, cutoff, ledger):
    now = datetime(2026, 12, 8, 14, 0, tzinfo=manual.IST).timestamp()
    option = contract(segment)
    posts = []

    def broker(method, path, *parameters):
        if path == '/positions':
            return 200, [dict(securityId='100', productType='INTRADAY', netQty=1, exchangeSegment=segment)]
        if method == 'GET':
            return 404, {'errorCode': 'DH-906', 'errorMessage': 'Order not visible yet'}
        posts.append(parameters[-1])
        if parameters[-1]['transactionType'] == 'BUY':
            return 200, dict(orderId='entry', orderStatus='TRADED', filledQty=1, averageTradedPrice=100)
        return None, {'error': 'Timeout'}

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker), patch.object(manual.time, 'time', return_value=now) as clock:
        manual.place_manual_option_order(option, mode='LIVE', live_confirmed=True, root=tmp_path, ledger=ledger)
        clock.return_value = datetime(2026, 12, 8, *cutoff, tzinfo=manual.IST).timestamp()
        with ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(manual.evaluate_and_manage_manual_positions, tmp_path, quotes={}, ledger=ledger)
                     for _ in range(2)]
            for task in tasks:
                task.result(timeout=6)
        manual.evaluate_and_manage_manual_positions(tmp_path, quotes={}, ledger=ledger)
    assert [row['transactionType'] for row in posts] == ['BUY', 'SELL']
    position, = manual.load_manual_positions(tmp_path, ledger=ledger)
    order, = position['exit_orders']
    assert order['reason'] == 'EOD_EXIT'
    assert order['correlation_id'] == posts[-1]['correlationId']
    assert order['broker_failures'][0]['http_status'] is None


def test_trade_lock_waits_past_old_timeout(tmp_path):
    started = Event()

    def writer():
        started.set()
        with publication_lock(tmp_path, manual.EQUITY_LEDGER.manual_namespace):
            return True

    with ThreadPoolExecutor(1) as pool:
        with publication_lock(tmp_path, manual.EQUITY_LEDGER.manual_namespace):
            future = pool.submit(writer)
            assert started.wait(2)
            sleep(.6)
            assert not future.done()
        assert future.result(timeout=2)


def test_ipv4_connection_resolves_a_records_and_preserves_tls_name():
    connection = IPv4Connection('api.dhan.co', 443, timeout=3)
    with patch('quant_dhan_http.socket.getaddrinfo', return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.10', 443)),
    ]) as dns, patch('quant_dhan_http.create_connection') as dial:
        assert connection._new_conn() is dial.return_value
    dns.assert_called_once_with('api.dhan.co', 443, socket.AF_INET, socket.SOCK_STREAM)
    assert dial.call_args.args == (('192.0.2.10', 443), 3)
    assert connection.host == 'api.dhan.co'


def test_dotenv_reloads_and_refreshes_without_changing_process_token(tmp_path, monkeypatch):
    path = tmp_path / '.env'
    monkeypatch.setenv('DHAN_ACCESS_TOKEN', 'stale')
    path.write_text('DHAN_CLIENT_ID=client\nDHAN_ACCESS_TOKEN=external\n'
                    'DHAN_PIN=1234\nDHAN_TOTP_SECRET=JBSWY3DPEHPK3PXP\n', encoding='utf-8')
    assert credentials(path) == ('client', 'external')
    with patch('step1_health_check.new_access_token', return_value='refreshed') as issue:
        assert refresh_access_token('client', 'stale', path) == 'external'
        assert refresh_access_token('client', 'external', path) == 'refreshed'
        assert credentials(path) == ('client', 'refreshed')
        issue.assert_called_once()


def _fill(order_id, qty, status='TRADED'):
    return dict(orderId=order_id, orderStatus=status, filledQty=qty, averageTradedPrice=100)


def _holding(sid, qty):
    return dict(securityId=sid, exchangeSegment='NSE_FNO', productType='INTRADAY', netQty=qty)


@pytest.fixture(params=['manual', 'basket'])
def execution(request, tmp_path):
    is_basket = request.param == 'basket'

    def resolve(name, expiry, strike, side, *args, **kwargs):
        return dict(contract('NSE_FNO', side), lot_size=65)

    def buy():
        if is_basket:
            return basket.enter_ce_pe_basket('NIFTY', '2099-12-01', 24000, 24000, mode='LIVE',
                                             live_confirmed=True, root=tmp_path, resolve_contract=resolve)
        return manual.place_manual_option_order(resolve(None, None, None, 'CE'), mode='LIVE',
                                                live_confirmed=True, root=tmp_path)

    def sell(ticket):
        if is_basket:
            return basket.close_basket(ticket['id'], root=tmp_path, live_confirmed=True)
        return manual.exit_manual_position(ticket['id'], root=tmp_path, live_confirmed=True)

    def tick():
        if is_basket:
            basket.evaluate_and_manage_baskets(tmp_path, quotes={})
            return basket.load_baskets(tmp_path)[0]['legs']['CE']
        manual.evaluate_and_manage_manual_positions(tmp_path, quotes={})
        return manual.load_manual_positions(tmp_path)[0]

    def saved():
        path = tmp_path / (basket.FILE if is_basket else manual.POSITIONS)
        record, = json.loads(path.read_text(encoding='utf-8'))
        return record['legs']['CE'] if is_basket else record

    return buy, sell, tick, saved


@pytest.mark.parametrize('cumulative', [35, 65], ids=['partial-cancel', 'fill-wins-cancel-race'])
def test_pending_exit_recovery_checks_terminal_fill_before_replacement(execution, live_environment, cumulative):
    buy, sell, tick, saved = execution
    ce_sells, cancellation = [], []
    final_status = None
    net_ce = 65

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, [_holding('100', net_ce), _holding('101', 65)]
        if method == 'DELETE':
            assert path == '/orders/ce-first'
            assert saved()['exit_orders'][0]['cancel_requested_at'] == live_environment.time.return_value
            cancellation.append(path)
            return (409, {'errorMessage': 'Already filled'}) if cumulative == 65 else (202, {})
        if path == '/orders/ce-first':
            if final_status is None:
                return 200, _fill('ce-first', 10, 'PARTIALLY_FILLED')
            if final_status == 'INCOMPLETE':
                return 200, dict(orderId='ce-first', orderStatus='CANCELLED')
            return 200, _fill('ce-first', cumulative, final_status)
        sid = payload['securityId']
        if payload['transactionType'] == 'BUY':
            return 200, _fill(f'buy-{sid}', 65)
        if sid == '101':
            return 200, _fill('pe-sell', 65)
        ce_sells.append(payload['quantity'])
        if len(ce_sells) == 1:
            return 200, dict(orderId='ce-first', orderStatus='PENDING')
        assert saved()['exit_orders'][0]['filled_qty'] == cumulative
        assert saved()['exit_orders'][0]['status'] == 'CANCELLED'
        return 200, _fill('ce-replacement', 65 - cumulative)

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        sell(buy())
        pending, = saved()['exit_orders']
        assert pending['submission_outcome'] == 'BROKER_ORDER_KNOWN'
        assert pending['pending_deadline_at'] == START.timestamp() + manual.EXIT_PENDING_TIMEOUT
        assert pending['reconciliation_deadline_at'] > pending['pending_deadline_at']
        live_environment.time.return_value = pending['pending_deadline_at']
        tick()
        assert cancellation == ['/orders/ce-first']
        assert ce_sells == [65]
        final_status = 'INCOMPLETE'
        live_environment.time.return_value += manual.AUTO_RETRY_SECONDS
        still_open = tick()
        assert still_open['exit_orders'][0]['filled_qty'] == 10
        assert ce_sells == [65]
        final_status = 'TRADED' if cumulative == 65 else 'CANCELLED'
        net_ce = 65 - cumulative
        live_environment.time.return_value += manual.AUTO_RETRY_SECONDS
        if net_ce:
            competing = dict(_holding('100', net_ce), orderStatus='PENDING')
            with patch.object(manual, '_broker_order_book', return_value=[competing]):
                blocked = tick()
            assert blocked['reconciliation_status'] == manual.RECONCILIATION_REQUIRED
            assert ce_sells == [65]
            live_environment.time.return_value += manual.AUTO_RETRY_SECONDS
        assert tick()['quantity'] == 0
    assert len(cancellation) == 1
    assert ce_sells == ([65] if cumulative == 65 else [65, 30])


@pytest.mark.parametrize('known', [True, False], ids=['never-confirmed-cancel', 'unknown-post'])
def test_unverified_exit_exhausts_recovery_and_never_replaces(execution, live_environment, known):
    buy, sell, tick, saved = execution
    ce_sells, cancels = [], []

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, [_holding('100', 65), _holding('101', 65)]
        if method == 'DELETE':
            cancels.append(path)
            return 202, {}
        if method == 'GET':
            if known:
                return 200, dict(orderId='ce-first', orderStatus='PENDING', filledQty=0)
            assert path.startswith('/orders/external/')
            return 404, {'errorMessage': 'Order not visible'}
        sid = payload['securityId']
        if payload['transactionType'] == 'BUY' or sid == '101':
            return 200, _fill(f"{payload['transactionType']}-{sid}", 65)
        ce_sells.append(payload['quantity'])
        return ((200, dict(orderId='ce-first', orderStatus='PENDING')) if known else
                (None, {'error': 'Timeout'}))

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        sell(buy())
        first, = saved()['exit_orders']
        live_environment.time.return_value = first['pending_deadline_at']
        tick()
        live_environment.time.return_value = first['reconciliation_deadline_at']
        order, = tick()['exit_orders']
        text = manual.RECOVERY_EXHAUSTED if known else manual.MANUAL_INTERVENTION_REQUIRED
        assert order['recovery_alert'].startswith(text)
        assert ce_sells == [65]
        assert cancels == (['/orders/ce-first'] if known else [])


def test_positive_deficit_reattributes_only_verified_external_sale(execution, live_environment):
    buy, sell, tick, saved = execution
    ce_sells = []

    def trade(order_id, trade_id, side, qty, at):
        return dict(_holding('100', 0), orderId=order_id, exchangeTradeId=trade_id,
                    transactionType=side, tradedQuantity=qty, exchangeTime=at.isoformat())

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, [_holding('100', 30), _holding('101', 65)]
        if path == '/trades':
            return 200, [trade('buy-100', 'entry-trade', 'BUY', 65, START),
                         trade('external-sell', 'external-trade', 'SELL', 35, START + timedelta(seconds=1))]
        sid = payload['securityId']
        if payload['transactionType'] == 'BUY':
            return 200, _fill(f'buy-{sid}', 65)
        if sid == '100':
            ce_sells.append(payload['quantity'])
        return 200, _fill(f'sell-{sid}', payload['quantity'])

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        ticket = buy()
        live_environment.time.return_value += 2
        sell(ticket)
    leg = saved()
    assert ce_sells == [30]
    assert leg['quantity'] == 0
    assert leg['external_closed_qty'] == 35
    assert leg['reconciliation_status'] == manual.PARTIAL_EXTERNAL_EXIT
    assert leg['external_reconciliation']['trade_ids'] == ['external-trade']


def test_positive_deficit_is_not_allocated_between_two_local_owners(tmp_path):
    posted = []

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, [_holding('100', 30)]
        assert method == 'POST' and payload['transactionType'] == 'BUY'
        posted.append(payload)
        return 200, _fill(f'buy-{len(posted)}', 65)

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        contract_spec = dict(contract('NSE_FNO'), lot_size=65)
        first = manual.place_manual_option_order(contract_spec, root=tmp_path, mode='LIVE', live_confirmed=True)
        manual.place_manual_option_order(contract_spec, root=tmp_path, mode='LIVE', live_confirmed=True)
        with pytest.raises(ValueError, match='RECONCILIATION_REQUIRED'):
            manual.exit_manual_position(first['id'], root=tmp_path, live_confirmed=True)
    assert len(posted) == 2
    assert [p['quantity'] for p in manual.load_manual_positions(tmp_path)] == [65, 65]


def test_single_empty_position_snapshot_never_marks_basket_closed(tmp_path, live_environment):
    positions = iter(([], [_holding('100', 65), _holding('101', 65)]))

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, next(positions)
        assert method == 'POST' and payload['transactionType'] == 'BUY'
        return 200, _fill(f"buy-{payload['securityId']}", 65)

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        basket.enter_ce_pe_basket('NIFTY', '2099-12-01', 24000, 24000, mode='LIVE', live_confirmed=True,
                                 root=tmp_path, resolve_contract=lambda name, expiry, strike, side, *a, **kw:
                                 dict(contract('NSE_FNO', side), lot_size=65))
        first, = basket.evaluate_and_manage_baskets(tmp_path, quotes={})
        assert first['status'] == 'ACTIVE' and first['exit_reason'] is None
        assert 'RECONCILIATION_REQUIRED' in first['error']
        assert 'unresolved issue' in basket.live_risk_issue(tmp_path, 'client')
        live_environment.time.return_value += basket.EXIT_RETRY_DELAY
        second, = basket.evaluate_and_manage_baskets(tmp_path, quotes={})
    assert second['status'] == 'ACTIVE' and second['error'] is None
    assert 'missing or stale quotes' in basket.live_risk_issue(tmp_path, 'client')


def test_live_gate_rejects_cutoff_stopped_watcher_missing_quotes_and_broker_orders(execution, live_environment):
    buy, sell, _, _ = execution
    posts = []

    def broker(method, path, client, token, payload=None):
        if path == '/positions':
            return 200, [_holding('100', 65), _holding('101', 65)]
        posts.append(payload['transactionType'])
        return 200, _fill(f"{payload['transactionType']}-{payload['securityId']}", 65)

    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', side_effect=broker):
        ticket = buy()
        live_environment.time.return_value = START.replace(hour=15, minute=16).timestamp()
        with pytest.raises(ValueError, match='15:15 IST EOD cutoff'):
            buy()
        live_environment.time.return_value = START.timestamp()
        with patch.object(basket, 'basket_monitor_heartbeat', return_value=START.timestamp()-60):
            with pytest.raises(ValueError, match='heartbeat is stale'):
                buy()
        with patch.object(manual, '_fresh_entry_quotes', return_value={}):
            with pytest.raises(ValueError, match='fresh broker quotes'):
                buy()
        with patch.object(manual, '_broker_order_book', return_value=[{'orderStatus': 'PART_TRADED'}]):
            with pytest.raises(ValueError, match='unresolved broker order'):
                buy()
        with patch.object(basket, 'basket_monitor_status', return_value=(False, None)):
            with pytest.raises(ValueError, match='watcher is stopped'):
                buy()
            live_environment.time.return_value = START.replace(hour=15, minute=16).timestamp()
            submitted = list(posts)
            sell(ticket)
    assert submitted and set(submitted) == {'BUY'}
    assert posts[len(submitted):] == ['SELL'] * len(submitted)


def test_live_gate_ignores_caller_price_and_rejects_stale_broker_trade(tmp_path):
    stale = (START - timedelta(seconds=31)).isoformat()
    packet = {'data': {'NSE_FNO': {'100': {'last_price': 100, 'last_trade_time': stale}}}}
    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_fresh_entry_quotes', side_effect=lambda keys: manual.fetch_market_ltps(keys, fresh_only=True)), \
            patch.object(manual, '_request', return_value=(200, packet)) as send:
        with pytest.raises(ValueError, match='fresh broker quotes'):
            manual.place_manual_option_order(contract('NSE_FNO'), root=tmp_path, mode='LIVE',
                                             live_confirmed=True, ltp=101)
    send.assert_called_once_with('POST', '/marketfeed/quote', 'client', 'token', {'NSE_FNO': [100]})
    assert not (tmp_path / manual.POSITIONS).exists()


def test_live_gate_checks_unresolved_ownership_across_equity_and_mcx(tmp_path):
    with patch.object(manual, '_credentials', return_value=('client', 'token')), patch.object(
            manual, '_request', return_value=(200, dict(orderId='pending-equity', orderStatus='PENDING'))) as send:
        manual.place_manual_option_order(contract('NSE_FNO'), root=tmp_path, mode='LIVE', live_confirmed=True)
        with pytest.raises(ValueError, match='unresolved LIVE buy or sell'):
            manual.place_manual_option_order(contract('MCX_COMM'), root=tmp_path, ledger=MCX_LEDGER,
                                             mode='LIVE', live_confirmed=True)
    assert send.call_count == 1
    assert not (tmp_path / MCX_LEDGER.positions).exists()


def test_mcx_entry_session_checks_morning_and_evening_holidays(tmp_path, live_environment):
    for month, day, hour, allowed in ((1, 1, 10, True), (1, 1, 17, False),
                                      (12, 25, 18, False), (11, 24, 10, False), (11, 24, 17, True)):
        live_environment.time.return_value = START.replace(month=month, day=day, hour=hour).timestamp()
        assert (manual.live_entry_issue(tmp_path, ('MCX_COMM',)) is None) == allowed
