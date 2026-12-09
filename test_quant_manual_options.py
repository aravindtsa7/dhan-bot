import csv
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

import requests
from streamlit.testing.v1 import AppTest

import quant_manual_options as manual


MASTER = """SEM_EXM_EXCH_ID,SEM_INSTRUMENT_NAME,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_LOT_UNITS,SEM_EXPIRY_DATE,SEM_STRIKE_PRICE,SEM_OPTION_TYPE
NSE,OPTIDX,100,NIFTY-Dec2099-24000-CE,65.0,2099-12-01 14:30:00,24000.00000,CE
NSE,OPTIDX,101,NIFTY-Dec2099-24100-CE,65,2099-12-01,24100,CE
NSE,OPTIDX,102,NIFTY-Dec2099-24000-PE,65,2099-12-01,24000,PE
NSE,OPTIDX,103,NIFTY-Dec2099-24000-CE,65,2099-12-29,24000,CE
NSE,OPTIDX,104,BANKNIFTY-Dec2099-55000-PE,30,2099-12-29,55000,PE
BSE,OPTIDX,105,SENSEX-Dec2099-80000-PE,20,2099-12-03,80000,PE
BSE,OPTIDX,106,SENSEX50-Dec2099-80000-PE,75,2099-12-03,80000,PE
BSE,OPTIDX,107,NIFTY-Dec2099-24000-CE,70,2099-12-01,24000,CE
NSE,OPTIDX,108,NIFTY-Oct2025-24000-CE,75,2025-10-28,24000,CE
"""


def response(code, data):
    return Mock(status_code=code, json=Mock(return_value=data))


def fill(order_id, quantity, price, status='TRADED'):
    return dict(orderId=order_id, orderStatus=status, filledQty=quantity, averageTradedPrice=price)


class ManualOptionsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lake = Path(temp.name)
        self.root = self.lake / 'paper_trades'
        self.master = self.lake / 'api-scrip-master.csv'
        self.master.write_text(MASTER, encoding='utf-8')
        self.contract = manual.resolve_option_contract('NIFTY', '2099-12-01', 24000, 'CE',
                                                      lake_root=self.lake)
        clock = self.enterContext(patch.object(manual, 'time', wraps=time))
        clock.time.return_value = datetime(2026, 12, 8, 10, 0, tzinfo=manual.IST).timestamp()
        self.enterContext(patch.object(manual, 'watcher_issue', return_value=None))
        self.enterContext(patch.object(manual, '_broker_order_book', return_value=[]))
        self.enterContext(patch.object(manual, '_fresh_entry_quotes', side_effect=lambda keys: dict.fromkeys(keys, 120)))
        for method in ('get', 'post', 'delete'):
            setattr(self, method, Mock(side_effect=AssertionError('Unexpected HTTP')))
        transport = patch('quant_manual_options.dhan_request',
                          side_effect=lambda method, url, **kw: getattr(self, method.lower())(url, **kw))
        transport.start()
        self.addCleanup(transport.stop)

    def test_exact_weekly_monthly_and_exchange_resolution(self):
        self.assertEqual(manual.list_option_expiries('NIFTY', lake_root=self.lake, as_of='2099-11-27'),
                         ['2099-12-01', '2099-12-29'])
        self.assertEqual(manual.list_option_strikes('NIFTY', '2099-12-01', 'CE', self.master),
                         [24000, 24100])
        self.assertEqual(manual.list_option_strikes('NIFTY', '2099-12-01', 'PE', self.master), [24000])
        self.assertEqual(self.contract, dict(underlying='NIFTY', security_id='100',
                         trading_symbol='NIFTY-Dec2099-24000-CE', lot_size=65, exchange_segment='NSE_FNO',
                         expiry='2099-12-01', strike=24000, option_type='CE'))
        for name, expiry, strike, sid, lot, segment in (
                ('NIFTY', '2099-12-01', 24000, '102', 65, 'NSE_FNO'),
                ('BANKNIFTY', '2099-12-29', 55000, '104', 30, 'NSE_FNO'),
                ('SENSEX', '2099-12-03', 80000, '105', 20, 'BSE_FNO')):
            contract = manual.resolve_option_contract(name, expiry, strike, 'PE', self.master)
            self.assertEqual((contract['security_id'], contract['lot_size'], contract['exchange_segment']),
                             (sid, lot, segment))
        self.assertIsNone(manual.resolve_option_contract('NIFTY', '2099-12-01', 24100, 'PE', self.master))

    def test_detailed_master_uses_underlying_and_dated_display_symbol(self):
        self.master.unlink()
        folder = self.lake / 'scrip_master'
        folder.mkdir()
        (folder / 'master.csv').write_text(
            'EXCH_ID,INSTRUMENT,SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,DISPLAY_NAME,LOT_SIZE,'
            'SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE\n'
            'BSE,OPTIDX,105,SENSEX,BSXOPT,SENSEX 03 DEC 80000 PUT,20,2099-12-03,80000,PE\n',
            encoding='utf-8')
        contract = manual.resolve_option_contract('SENSEX', '2099-12-03', 80000, 'PE', lake_root=self.lake)
        self.assertEqual(contract['trading_symbol'], 'SENSEX 03 DEC 80000 PUT')

    def test_paper_buy_mark_and_exit_have_lot_scaled_pnl(self):
        position = manual.place_manual_option_order(self.contract, 2, ltp=120, root=self.root)
        self.assertEqual((position['quantity'], position['entry_price'], position['mode']), (130, 120, 'PAPER'))
        quotes = {('NSE_FNO', '100'): 132.5}
        marked, = manual.load_manual_positions(self.root, quotes=quotes)
        self.assertEqual(marked['unrealized_pnl'], 1625)
        closed, = manual.exit_all_manual_positions(quotes=quotes, root=self.root)
        self.assertEqual((closed['status'], closed['quantity'], closed['realized_pnl']), ('CLOSED', 0, 1625))
        self.assertIsNone(manual.load_manual_positions(self.root)[0]['unrealized_pnl'])
        self.assertEqual(manual.exit_all_manual_positions(quotes=quotes, root=self.root), [])
        with self.assertRaisesRegex(ValueError, 'no longer open'):
            manual.exit_manual_position(position['id'], ltp=132.5, root=self.root)
        with (self.root / manual.ORDERS).open(encoding='utf-8', newline='') as stream:
            orders = list(csv.DictReader(stream))
        self.assertEqual([row['side'] for row in orders], ['BUY', 'SELL'])
        self.assertEqual([row['filled_qty'] for row in orders], ['130', '130'])
        self.assertEqual(float(orders[1]['realized_pnl']), 1625)
        self.post.assert_not_called()

    @patch('quant_manual_options.fetch_option_ltp', return_value=None)
    def test_paper_limits_require_a_quote_and_fill_only_when_the_limit_is_marketable(self, quote):
        with self.assertRaisesRegex(ValueError, 'LTP is unavailable'):
            manual.place_manual_option_order(self.contract, root=self.root)
        with self.assertRaisesRegex(ValueError, 'LTP is unavailable'):
            manual.place_manual_option_order(self.contract, order_type='LIMIT', limit_price=100, root=self.root)
        with self.assertRaisesRegex(ValueError, 'below the current LTP'):
            manual.place_manual_option_order(self.contract, order_type='LIMIT', limit_price=99, ltp=100, root=self.root)
        self.assertEqual(manual.load_manual_positions(self.root), [])
        self.assertEqual(manual.load_manual_order_history(self.root), [])
        position = manual.place_manual_option_order(self.contract, order_type='LIMIT', limit_price=105,
                                                     ltp=100, root=self.root)
        self.assertEqual(position['entry_price'], 100)
        with self.assertRaisesRegex(ValueError, 'PAPER exit'):
            manual.exit_manual_position(position['id'], root=self.root)
        self.assertEqual(manual.load_manual_positions(self.root)[0]['status'], 'OPEN')

    @patch('quant_manual_options.time.sleep')
    @patch('quant_manual_options._credentials', return_value=('test-client', 'expired-token'))
    @patch('step6_paper_trader.refresh_access_token', return_value='renewed-token')
    def test_ltp_auth_retry_and_offline_fallback(self, refresh, credentials, sleep):
        self.post.side_effect = [
            response(403, {}), response(200, {'data': {'BSE_FNO': {'105': {'last_price': 87.25}}}}),
            requests.ConnectionError(),
        ]
        self.assertEqual(manual.fetch_option_ltp('105', 'BSE_FNO'), 87.25)
        refresh.assert_called_once_with('test-client', 'expired-token')
        call = self.post.call_args
        self.assertEqual(call.args, ('https://api.dhan.co/v2/marketfeed/ltp',))
        self.assertEqual(call.kwargs['headers']['access-token'], 'renewed-token')
        self.assertEqual(call.kwargs['json'], {'BSE_FNO': [105]})
        self.assertIsNone(manual.fetch_option_ltp('105', 'BSE_FNO'))

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_live_limit_buy_and_market_sell_payloads_and_audit(self, credentials):
        self.post.side_effect = [response(200, {'orderId': 'A1', 'orderStatus': 'PENDING'}),
                                 response(200, fill('A2', 40, 117.5))]
        self.get.side_effect = [
            response(200, fill('A1', 40, 109)),
            response(200, [{'securityId': '105', 'exchangeSegment': 'BSE_FNO',
                            'productType': 'MARGIN', 'netQty': 40}]),
        ]
        contract = manual.resolve_option_contract('SENSEX', '2099-12-03', 80000, 'PE', self.master)
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            manual.place_manual_option_order(contract, mode='LIVE', root=self.root)
        bought = manual.place_manual_option_order(contract, 2, mode='LIVE', product='MARGIN',
                                                  order_type='LIMIT', limit_price=110,
                                                  live_confirmed=True, root=self.root)
        self.assertEqual((bought['status'], bought['quantity']), ('ENTRY PENDING', 0))
        manual.refresh_manual_orders(self.root)
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            manual.exit_manual_position(bought['id'], root=self.root)
        sold = manual.exit_manual_position(bought['id'], live_confirmed=True, root=self.root)
        self.assertEqual((sold['status'], sold['realized_pnl']), ('CLOSED', 340))
        self.assertEqual(self.post.call_count, 2)
        common = dict(dhanClientId='test-client', exchangeSegment='BSE_FNO', productType='MARGIN',
                      validity='DAY', securityId='105', quantity=40, disclosedQuantity=0,
                      triggerPrice=0, afterMarketOrder=False)
        for call, side, kind, price in zip(self.post.call_args_list, ('BUY', 'SELL'), ('LIMIT', 'MARKET'), (110, 0)):
            self.assertEqual(call.args, ('https://api.dhan.co/v2/orders',))
            payload = dict(call.kwargs['json'])
            self.assertRegex(payload.pop('correlationId'), r'^manual-[0-9a-f]{22}$')
            self.assertEqual(payload, dict(common, transactionType=side, orderType=kind, price=price))
        audit = manual.load_manual_order_history(self.root)
        self.assertEqual([row['order_id'] for row in audit if row['response']], ['A2', 'A1', 'A1'])
        self.assertEqual(json.loads(audit[1]['request'])['transactionType'], 'SELL')
        self.assertNotIn('test-token', (self.root / manual.ORDERS).read_text(encoding='utf-8'))

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_timeout_reconciles_by_correlation_and_does_not_resubmit(self, credentials):
        self.post.side_effect = requests.Timeout()
        bought = manual.place_manual_option_order(self.contract, mode='LIVE', live_confirmed=True, root=self.root)
        self.assertEqual(bought['status'], 'ENTRY PENDING')
        with self.assertRaisesRegex(ValueError, 'unresolved LIVE buy'):
            manual.place_manual_option_order(self.contract, mode='LIVE', live_confirmed=True, root=self.root)
        tag = bought['entry_order']['correlation_id']
        self.get.side_effect = [
            response(200, fill('L1', 0, 0, 'PENDING')),
            response(200, fill('L1', 65, 120)),
            response(200, []),
        ]
        manual.refresh_manual_orders(self.root)
        self.assertEqual(self.get.call_args.args, ('https://api.dhan.co/v2/orders/external/' + tag,))
        manual.refresh_manual_orders(self.root)
        self.assertEqual(self.get.call_args.args, ('https://api.dhan.co/v2/orders/L1',))
        with self.assertRaisesRegex(ValueError, 'RECONCILIATION_REQUIRED'):
            manual.exit_manual_position(bought['id'], live_confirmed=True, root=self.root)
        self.post.assert_called_once()

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_partial_live_exit_preserves_remaining_quantity_and_realized_pnl(self, credentials):
        self.post.side_effect = [response(200, fill('B1', 130, 100)),
                                 response(200, {'orderId': 'S1', 'orderStatus': 'PENDING'}),
                                 response(200, fill('S2', 65, 117))]
        holding = {'securityId': '100', 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY'}
        self.get.side_effect = [
            response(200, [dict(holding, netQty=130)]),
            response(200, fill('S1', 65, 110, 'CANCELLED')),
            response(200, [dict(holding, netQty=65)]),
        ]
        bought = manual.place_manual_option_order(self.contract, 2, mode='LIVE', live_confirmed=True, root=self.root)
        pending = manual.exit_manual_position(bought['id'], live_confirmed=True, root=self.root)
        self.assertEqual(pending['status'], 'EXIT PENDING')
        with self.assertRaisesRegex(ValueError, 'no longer open'):
            manual.exit_manual_position(bought['id'], live_confirmed=True, root=self.root)
        manual.refresh_manual_orders(self.root)
        remaining, = manual.load_manual_positions(self.root, quotes={('NSE_FNO', '100'): 112})
        self.assertEqual((remaining['status'], remaining['quantity'], remaining['realized_pnl'],
                          remaining['unrealized_pnl']), ('OPEN', 65, 650, 780))
        closed = manual.exit_manual_position(bought['id'], live_confirmed=True, root=self.root)
        self.assertEqual((closed['status'], closed['realized_pnl']), ('CLOSED', 1755))
        self.assertEqual(self.post.call_args.kwargs['json']['quantity'], 65)

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_watcher_protects_partial_live_entry_and_sells_final_verified_quantity(self, credentials):
        self.post.side_effect = [response(200, fill('B1', 30, 100, 'PART_TRADED')),
                                 response(200, fill('S1', 45, 110))]
        holding = {'securityId': '100', 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY', 'netQty': 45}
        requests_seen = []

        def get(url, **kwargs):
            requests_seen.append(('GET', url.rsplit('/', 1)[-1]))
            if url.endswith('/positions'):
                return response(200, [holding])
            if ('DELETE', 'B1') in requests_seen:
                return response(200, fill('B1', 45, 100, 'CANCELLED'))
            return response(200, fill('B1', 30, 100, 'PART_TRADED'))

        def delete(url, **kwargs):
            requests_seen.append(('DELETE', url.rsplit('/', 1)[-1]))
            return response(202, {})

        self.get.side_effect = get
        self.delete.side_effect = delete
        bought = manual.place_manual_option_order(self.contract, mode='LIVE', live_confirmed=True,
                                                  target_profit=250, stop_loss=250, root=self.root)
        key = ('NSE_FNO', '100')
        watched, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 104})
        self.assertEqual((watched['status'], watched['quantity']), ('ENTRY PENDING', 30))
        self.assertEqual(manual.manual_watch_instruments(self.root), {key})
        self.delete.assert_not_called()
        self.assertEqual(self.post.call_count, 1)

        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 110})
        self.assertEqual((closed['id'], closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         (bought['id'], 'CLOSED', 'TARGET_PROFIT_HIT', 450))
        self.assertEqual(requests_seen[-3:], [('DELETE', 'B1'), ('GET', 'B1'), ('GET', 'positions')])
        sell = self.post.call_args.kwargs['json']
        self.assertEqual((sell['transactionType'], sell['quantity']), ('SELL', 45))

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_partial_manual_exit_waits_for_confirmed_cancellation_even_without_auto_rules(self, credentials):
        self.post.side_effect = [response(200, fill('B1', 30, 100, 'PART_TRADED')),
                                 response(200, fill('S1', 30, 95))]
        self.delete.side_effect = [response(202, {})]
        self.get.side_effect = [response(200, {'orderId': 'B1', 'orderStatus': 'CANCELLED'}),
                                response(200, fill('B1', 30, 100, 'CANCELLED')),
                                response(200, [{'securityId': '100', 'exchangeSegment': 'NSE_FNO',
                                                'productType': 'INTRADAY', 'netQty': 30}])]
        bought = manual.place_manual_option_order(self.contract, mode='LIVE', live_confirmed=True, root=self.root)
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            manual.exit_all_manual_positions(root=self.root)
        self.delete.assert_not_called()
        pending, = manual.exit_all_manual_positions(root=self.root, live_confirmed=True)
        self.assertEqual((pending['id'], pending['status'], pending['pending_entry_exit']),
                         (bought['id'], 'ENTRY PENDING', 'MANUAL_EXIT'))
        self.assertEqual(self.post.call_count, 1)

        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={})
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'MANUAL_EXIT', -150))
        self.assertEqual(self.post.call_args.kwargs['json']['quantity'], 30)
        self.delete.assert_called_once()

    @patch('quant_live_ui.market_quotes')
    @patch('quant_paper_ui.watcher')
    def test_ticket_atm_pe_buy_exit_and_live_confirmation(self, monitor, quotes):
        prices = {('IDX_I', '13'): 24010, ('NSE_FNO', '100'): 100, ('NSE_FNO', '102'): 112}
        quotes.side_effect = lambda keys, **kwargs: {key: prices[key] for key in keys if key in prices}
        app = AppTest.from_string('from quant_paper_ui import render_manual_option_ticket\n'
                                  f'render_manual_option_ticket({str(self.lake)!r})', default_timeout=10).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key='manual_strike_NIFTY_2099-12-01_CE').value, 24000)
        self.assertEqual(app.number_input(key='manual_target_INR').value, 250.0)
        self.assertEqual(app.number_input(key='manual_stop_INR').value, 300.0)
        app.selectbox(key='manual_sl_tp_unit').select('POINTS').run()
        self.assertEqual(app.number_input(key='manual_target_POINTS').value, 5.0)
        self.assertEqual(app.number_input(key='manual_stop_POINTS').value, 5.0)
        self.assertTrue(app.checkbox(key='manual_auto_exit').value)
        app.selectbox(key='manual_option_type').select('PE').run()
        self.assertEqual(app.button(key='manual_buy').label, 'BUY PE')
        app.button(key='manual_buy').click().run()
        self.assertFalse(app.exception)
        position, = manual.load_manual_positions(self.root)
        self.assertEqual((position['sl_tp_unit'], position['target_profit']), ('POINTS', 5))
        monitor.assert_called_once_with(str(self.root))
        app.number_input(key=f"manual_edit_target_{position['id']}").set_value(7.0)
        next(button for button in app.button if button.label == 'Update Target / SL').click().run()
        self.assertEqual(manual.load_manual_positions(self.root)[0]['target_profit'], 7)
        app.button(key='manual_refresh_ltp').click().run()
        app.button(key=f"manual_exit_{position['id']}").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(manual.load_manual_positions(self.root)[0]['status'], 'CLOSED')
        app.selectbox(key='manual_mode').select('LIVE').run()
        self.assertTrue(app.button(key='manual_buy').disabled)
        app.checkbox(key='manual_confirm_live').check().run()
        self.assertFalse(app.button(key='manual_buy').disabled)
        app.selectbox(key='manual_mode').select('PAPER').run()
        app.selectbox(key='manual_mode').select('LIVE').run()
        self.assertFalse(app.checkbox(key='manual_confirm_live').value)
        self.post.assert_not_called()

    @patch('quant_manual_options.fetch_market_ltps')
    def test_ce_inr_and_pe_points_targets_share_one_quote_batch(self, fetch):
        pe = manual.resolve_option_contract('NIFTY', '2099-12-01', 24000, 'PE', self.master)
        ce = manual.place_manual_option_order(self.contract, 2, ltp=120, root=self.root,
                                              sl_tp_unit='INR', target_profit=250, stop_loss=300)
        put = manual.place_manual_option_order(pe, ltp=140, root=self.root,
                                               sl_tp_unit='POINTS', target_profit=5, stop_loss=5)
        prices = {('NSE_FNO', '100'): 122, ('NSE_FNO', '102'): 145}
        fetch.return_value = prices
        closed = manual.evaluate_and_manage_manual_positions(self.root)
        fetch.assert_called_once_with(set(prices))
        self.assertEqual([p['id'] for p in closed], [ce['id'], put['id']])
        self.assertEqual([(p['status'], p['exit_reason'], p['realized_pnl']) for p in closed],
                         [('CLOSED', 'TARGET_PROFIT_HIT', 260), ('CLOSED', 'TARGET_PROFIT_HIT', 325)])
        self.assertEqual([row['exit_reason'] for row in manual.load_manual_order_history(self.root) if row['side'] == 'SELL'],
                         ['TARGET_PROFIT_HIT', 'TARGET_PROFIT_HIT'])
        self.post.assert_not_called()

    def test_stop_loss_uses_updated_rupee_threshold_and_works_without_target(self):
        position = manual.place_manual_option_order(self.contract, ltp=120, root=self.root, stop_loss=500)
        quote = {('NSE_FNO', '100'): 115}
        self.assertEqual(manual.evaluate_and_manage_manual_positions(self.root, quotes=quote)[0]['status'], 'OPEN')
        updated = manual.update_manual_position_targets(position['id'], stop_loss=300, root=self.root)
        self.assertTrue(updated['auto_exit_enabled'])
        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes=quote)
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'STOP_LOSS_HIT', -325))

    def test_breakeven_arms_persistently_and_exits_at_entry(self):
        manual.place_manual_option_order(self.contract, ltp=120, root=self.root, sl_tp_unit='POINTS',
                                         target_profit=10, stop_loss=5, trailing_breakeven_trigger=3)
        key = ('NSE_FNO', '100')
        before, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 122.95})
        self.assertFalse(before['trailing_breakeven_armed'])
        armed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 123})
        self.assertTrue(armed['trailing_breakeven_armed'])
        self.assertTrue(manual.load_manual_positions(self.root)[0]['trailing_breakeven_armed'])
        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 120})
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'TRAILING_SL_HIT', 0))

    def test_inr_charge_buffer_uses_net_threshold(self):
        manual.place_manual_option_order(self.contract, ltp=120, root=self.root, target_profit=250,
                                         include_charges_buffer=True)
        key = ('NSE_FNO', '100')
        opened, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 124})
        self.assertEqual((opened['status'], opened['unrealized_pnl']), ('OPEN', 260))
        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 128})
        self.assertEqual(closed['exit_reason'], 'TARGET_PROFIT_HIT')

    def test_three_lot_stop_uses_gross_even_when_charges_exceed_stop(self):
        key = ('NSE_FNO', '100')
        with patch('quant_manual_options.time.time', return_value=2_000_000_000.0) as clock:
            position = manual.place_manual_option_order(self.contract, 3, ltp=4000, root=self.root,
                                                        stop_loss=300, include_charges_buffer=True)
            self.assertGreater(manual.estimate_option_charges(position, 4000, 4000, 195, '2026-11-27'), 300)
            clock.return_value += 0.5
            opened, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 4000})
            self.assertTrue(manual.in_entry_grace(opened, clock.return_value))
            self.assertEqual((opened['status'], opened['unrealized_pnl']), ('OPEN', 0))
            opened, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 3999})
            self.assertEqual((opened['status'], opened['unrealized_pnl']), ('OPEN', -195))
            closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 3998})
            self.assertEqual((closed['exit_reason'], closed['realized_pnl']), ('STOP_LOSS_HIT', -390))

    def test_buffered_breakeven_remains_price_driven(self):
        manual.place_manual_option_order(self.contract, 3, ltp=4000, root=self.root, stop_loss=300,
                                         trailing_breakeven_trigger=400, include_charges_buffer=True)
        key = ('NSE_FNO', '100')
        armed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 4003})
        self.assertTrue(armed['trailing_breakeven_armed'])
        opened, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 4001})
        self.assertEqual(opened['status'], 'OPEN')
        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={key: 4000})
        self.assertEqual((closed['exit_reason'], closed['realized_pnl']), ('TRAILING_SL_HIT', 0))

    def test_legacy_position_and_csv_load_without_enabling_automation(self):
        old = manual.place_manual_option_order(self.contract, ltp=120, root=self.root, target=5, stop_loss=5)
        alternate = self.lake / 'legacy'
        alternate.mkdir()
        legacy = dict(old)
        for key in ('sl_tp_unit', 'target_profit', 'auto_exit_enabled', 'live_auto_exit_authorized'):
            legacy.pop(key)
        (alternate / manual.POSITIONS).write_text(json.dumps([legacy]), encoding='utf-8')
        (alternate / manual.ORDERS).write_text(','.join(manual.COLUMNS[:-1]) + '\n',
                                              encoding='utf-8')
        opened, = manual.evaluate_and_manage_manual_positions(alternate, quotes={('NSE_FNO', '100'): 130})
        self.assertEqual((opened['status'], opened['sl_tp_unit'], opened['target_profit'], opened['auto_exit_enabled']),
                         ('OPEN', 'POINTS', 5, False))
        manual.exit_manual_position(old['id'], ltp=130, root=alternate)
        self.assertEqual(manual.load_manual_order_history(alternate)[0]['exit_reason'], 'MANUAL_EXIT')

    @patch('quant_manual_options._credentials', return_value=('test-client', 'test-token'))
    def test_live_auto_exit_posts_once_and_books_actual_broker_fill(self, credentials):
        self.post.side_effect = [response(200, fill('BUY1', 65, 120)), requests.Timeout()]
        self.get.side_effect = [
            response(200, [{'securityId': '100', 'exchangeSegment': 'NSE_FNO',
                            'productType': 'INTRADAY', 'netQty': 65}]),
            response(200, fill('SELL1', 65, 124)),
        ]
        bought = manual.place_manual_option_order(self.contract, mode='LIVE', live_confirmed=True, root=self.root,
                                                  target_profit=250, stop_loss=300)
        pending, = manual.evaluate_and_manage_manual_positions(self.root, quotes={('NSE_FNO', '100'): 125})
        self.assertEqual((pending['status'], pending['realized_pnl']), ('EXIT PENDING', 0))
        sell = self.post.call_args.kwargs['json']
        self.assertEqual(self.post.call_args.args, ('https://api.dhan.co/v2/orders',))
        self.assertEqual((sell['transactionType'], sell['orderType'], sell['securityId'], sell['quantity']),
                         ('SELL', 'MARKET', '100', 65))
        closed, = manual.evaluate_and_manage_manual_positions(self.root, quotes={})
        self.assertEqual((closed['id'], closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         (bought['id'], 'CLOSED', 'TARGET_PROFIT_HIT', 260))
        self.assertTrue(self.get.call_args.args[0].endswith('/orders/external/' + sell['correlationId']))
        self.assertEqual(self.post.call_count, 2)

    def test_shared_watcher_runs_manual_targets_without_a_page_session(self):
        from quant_ce_pe_basket import start_basket_monitor, stop_basket_monitor
        manual.place_manual_option_order(self.contract, ltp=120, root=self.root, target_profit=250)
        done = Event()
        evaluate = manual.evaluate_and_manage_manual_positions

        def check(root):
            result = evaluate(root)
            if result[0]['status'] == 'CLOSED':
                done.set()
            return result

        with patch('quant_manual_options.fetch_market_ltps', return_value={('NSE_FNO', '100'): 124}), \
                patch('quant_manual_options.evaluate_and_manage_manual_positions', side_effect=check):
            self.addCleanup(stop_basket_monitor, self.root)
            thread = manual.start_manual_monitor(self.root, interval=.02)
            self.assertIs(thread, start_basket_monitor(self.root))
            self.assertTrue(done.wait(4))
            self.assertTrue(stop_basket_monitor(self.root))
        self.assertEqual(manual.load_manual_positions(self.root)[0]['exit_reason'], 'TARGET_PROFIT_HIT')

    @patch('quant_manual_options.fetch_market_ltps')
    @patch('quant_ce_pe_basket.time.time', return_value=2_000_000_000.0)
    def test_manual_and_basket_share_a_batch_for_overlapping_contracts(self, clock, fetch):
        import quant_ce_pe_basket as baskets

        ce, pe = ('NSE_FNO', '100'), ('NSE_FNO', '102')
        baskets.enter_ce_pe_basket('NIFTY', '2099-12-01', 24000, 24000, lake_root=self.lake,
                                   quotes={ce: 120, pe: 140}, target_profit_inr=5000)
        manual.place_manual_option_order(self.contract, ltp=120, root=self.root, target_profit=250)
        fetch.return_value = {ce: 124, pe: 140}
        quotes = baskets._shared_watch_quotes(self.root)
        fetch.assert_called_once_with({ce, pe})
        self.assertEqual(baskets.evaluate_and_manage_baskets(self.root, quotes=quotes)[0]['status'], 'ACTIVE')
        self.assertEqual(manual.evaluate_and_manage_manual_positions(self.root, quotes=quotes)[0]['status'], 'CLOSED')
        self.assertEqual(fetch.call_count, 1)


if __name__ == '__main__':
    unittest.main()
