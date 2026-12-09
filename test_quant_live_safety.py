"""Regression tests for failure evidence, IPv4 and durable live-order intent."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import socket
from threading import Event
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
