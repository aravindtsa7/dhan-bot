import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

import quant_ce_pe_basket as basket
import quant_manual_options as manual
from quant_publication import PublicationBusyError

MASTER = """SEM_EXM_EXCH_ID,SEM_INSTRUMENT_NAME,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_LOT_UNITS,SEM_EXPIRY_DATE,SEM_STRIKE_PRICE,SEM_OPTION_TYPE
NSE,OPTIDX,101,NIFTY-Dec2099-24000-PE,65,2099-12-03,24000,PE
NSE,OPTIDX,102,NIFTY-Dec2099-24100-CE,65,2099-12-03,24100,CE
"""
PE = ('NSE_FNO', '101')
CE = ('NSE_FNO', '102')
ENTRY = {PE: 140, CE: 120}
TARGET = {PE: 180, CE: 90}
SESSION_START = datetime(2026, 11, 27, 9, 20, tzinfo=manual.IST)


def fill(order_id, quantity, price, status='TRADED'):
    return dict(orderId=order_id, orderStatus=status, filledQty=quantity, averageTradedPrice=price)


class BasketTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lake = Path(temp.name)
        self.root = self.lake / 'paper_trades'
        (self.lake / 'api-scrip-master.csv').write_text(MASTER, encoding='utf-8')
        clock = patch.object(basket, 'time', wraps=time)
        self.clock = clock.start()
        self.clock.time.return_value = SESSION_START.timestamp()
        self.addCleanup(clock.stop)
        manual_clock = self.enterContext(patch.object(manual, 'time', wraps=time))
        manual_clock.time.side_effect = self.clock.time
        self.enterContext(patch.object(manual, 'watcher_issue', return_value=None))
        self.enterContext(patch.object(manual, '_broker_order_book', return_value=[]))
        self.enterContext(patch.object(manual, '_fresh_entry_quotes', return_value=ENTRY))
        self.addCleanup(basket.stop_basket_monitor, self.root)
        allowed = patch('quant_manual_options._request', side_effect=AssertionError('Unexpected broker request'))
        self.broker = allowed.start()
        self.addCleanup(allowed.stop)

    def enter(self, *, quotes=ENTRY, **kwargs):
        return basket.enter_ce_pe_basket('NIFTY', '2099-12-03', 24100, 24000, lake_root=self.lake,
                                        quotes=quotes, **kwargs)

    def saved(self):
        return json.loads((self.root / basket.FILE).read_text(encoding='utf-8'))

    def test_requested_profit_example_closes_both_legs_at_same_snapshot(self):
        opened = self.enter()
        self.assertEqual(opened['status'], 'ACTIVE')
        self.assertEqual({leg['quantity'] for leg in opened['legs'].values()}, {65})
        marked, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 180})
        self.assertEqual(marked['status'], 'ACTIVE')
        self.assertIsNone(marked['net_mtm'])
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'TARGET_PROFIT_HIT', 650))
        self.assertEqual(closed['legs']['PE']['realized_pnl'], 2600)
        self.assertEqual(closed['legs']['CE']['realized_pnl'], -1950)
        self.assertEqual({side: leg['exit_price'] for side, leg in closed['legs'].items()}, {'PE': 180, 'CE': 90})
        self.assertEqual([leg['quantity'] for leg in closed['legs'].values()], [0, 0])
        self.assertEqual(self.saved(), [closed])
        self.assertEqual(basket.close_basket(opened['id'], root=self.root), closed)
        self.broker.assert_not_called()

    def test_stop_loss_closes_pair_and_deducts_estimated_charges(self):
        self.enter(max_loss_inr=500, include_charges_buffer=True)
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 136, CE: 116})
        self.assertEqual(closed['exit_reason'], 'MAX_LOSS_HIT')
        self.assertEqual(closed['gross_realized_pnl'], -520)
        self.assertGreater(closed['estimated_charges'], 0)
        self.assertAlmostEqual(closed['realized_pnl'], -520 - closed['estimated_charges'])

    def test_charge_buffer_applies_before_triggering_target(self):
        self.enter(target_profit_inr=650, include_charges_buffer=True)
        marked, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual(marked['status'], 'ACTIVE')
        self.assertEqual(marked['gross_mtm'], 650)
        self.assertLess(marked['effective_mtm'], 650)

    def test_three_lot_basket_stops_on_price_loss_even_during_entry_grace(self):
        with patch('quant_manual_options.time.time', return_value=2_000_000_000.0) as clock:
            self.clock.time.side_effect = clock
            self.enter(lots=3, max_loss_inr=300, include_charges_buffer=True, quotes={PE: 4000, CE: 4000})
            clock.return_value += 0.5
            flat, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 4000, CE: 4000})
            self.assertEqual((flat['status'], flat['gross_mtm']), ('ACTIVE', 0))
            self.assertLess(flat['net_mtm'], -300)
            small_move, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 3999, CE: 4000})
            self.assertEqual((small_move['status'], small_move['gross_mtm']), ('ACTIVE', -195))
            closed, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 3999, CE: 3999})
            self.assertEqual((closed['exit_reason'], closed['gross_realized_pnl']), ('MAX_LOSS_HIT', -390))

    def test_basket_trailing_profit_lock_arms_and_exits_on_net_mtm(self):
        self.enter(target_profit_inr=1000, max_loss_inr=300, include_charges_buffer=True,
                   trailing_lock_trigger_inr=300, trailing_lock_floor_inr=130)
        waiting, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 145, CE: 120})
        self.assertEqual(waiting['gross_mtm'], 325)
        self.assertLess(waiting['net_mtm'], 300)
        self.assertFalse(waiting['trailing_armed'])
        armed, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 148, CE: 120})
        self.assertTrue(armed['trailing_armed'])
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 143, CE: 120})
        self.assertEqual(closed['exit_reason'], 'TRAILING_LOCK_HIT')
        self.assertEqual(closed['gross_realized_pnl'], 195)
        self.assertLessEqual(closed['realized_pnl'], 130)

    def test_trailing_lock_persists_after_trigger_and_closes_on_floor(self):
        self.enter(target_profit_inr=1000, trailing_lock_trigger_inr=300, trailing_lock_floor_inr=130)
        basket.evaluate_and_manage_baskets(self.root, quotes={PE: 145, CE: 120})
        self.assertTrue(self.saved()[0]['trailing_armed'])
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 142, CE: 120})
        self.assertEqual((closed['exit_reason'], closed['realized_pnl']), ('TRAILING_LOCK_HIT', 130))

    def test_unfillable_entry_or_missing_square_off_quote_changes_neither_leg(self):
        with self.assertRaisesRegex(ValueError, 'immediately fillable'):
            self.enter(pe_order_type='LIMIT', pe_limit_price=139)
        self.assertFalse((self.root / basket.FILE).exists())
        opened = self.enter()
        with self.assertRaisesRegex(ValueError, 'both PAPER legs'):
            basket.close_basket(opened['id'], root=self.root, quotes={PE: 150})
        self.assertEqual(self.saved(), [opened])
        closed = basket.close_basket(opened['id'], root=self.root, quotes=ENTRY)
        self.assertEqual((closed['status'], closed['exit_reason']), ('CLOSED', 'MANUAL_EXIT'))

    def test_paper_eod_latches_at_1515_and_waits_for_both_quotes(self):
        self.assertEqual(self.enter()['eod_exit_time'], '15:15')
        self.clock.time.return_value = SESSION_START.replace(hour=15, minute=14, second=59).timestamp()
        before, = basket.evaluate_and_manage_baskets(self.root, quotes=ENTRY)
        self.assertEqual((before['status'], before['exit_reason']), ('ACTIVE', None))
        self.clock.time.return_value += 1
        waiting, = basket.evaluate_and_manage_baskets(self.root, quotes={PE: 140})
        self.assertEqual((waiting['status'], waiting['exit_reason']), ('ACTIVE', 'EOD_EXIT'))
        self.assertIn('both PAPER legs', waiting['error'])
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual((closed['status'], closed['exit_reason']), ('CLOSED', 'EOD_EXIT'))

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_eod_uses_default_for_legacy_basket_and_sells_without_quotes(self, credentials):
        def broker(method, path, client, token, payload=None):
            if path == '/positions':
                return 200, [dict(securityId=sid, exchangeSegment=segment, productType='INTRADAY', netQty=65)
                             for segment, sid in (PE, CE)]
            self.assertEqual((method, path), ('POST', '/orders'))
            key = payload['exchangeSegment'], payload['securityId']
            return 200, fill(payload['transactionType'] + key[1], 65, ENTRY[key])

        self.broker.side_effect = broker
        self.enter(mode='LIVE', live_confirmed=True)
        stored = self.saved()
        stored[0].pop('eod_exit_time')
        (self.root / basket.FILE).write_text(json.dumps(stored), encoding='utf-8')
        self.clock.time.return_value = SESSION_START.replace(hour=15, minute=15).timestamp()
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual((closed['status'], closed['exit_reason'], closed['eod_exit_time']),
                         ('CLOSED', 'EOD_EXIT', '15:15'))
        self.assertEqual([leg['exit_orders'][0]['filled_qty'] for leg in closed['legs'].values()], [65, 65])

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_pending_exit_does_not_block_rejected_sibling_and_attempt_limits_are_independent(self, credentials):
        sells = []
        pe_pending = True

        def broker(method, path, client, token, payload=None):
            if path == '/positions':
                return 200, [dict(securityId=sid, exchangeSegment=segment, productType='INTRADAY', netQty=65)
                             for segment, sid in (PE, CE)]
            if path == '/orders/pe-exit':
                if method == 'DELETE':
                    return 202, {}
                return 200, fill('pe-exit', 0, 0, 'PENDING' if pe_pending else 'CANCELLED')
            self.assertEqual((method, path), ('POST', '/orders'))
            key = payload['exchangeSegment'], payload['securityId']
            if payload['transactionType'] == 'BUY':
                return 200, fill('buy-' + key[1], 65, ENTRY[key])
            sells.append(key)
            self.assertEqual(payload['quantity'], 65)
            if key == CE:
                return 400, {'errorMessage': 'rejected by broker'}
            if pe_pending:
                return 200, dict(orderId='pe-exit', orderStatus='PENDING')
            return 200, fill('pe-retry', 65, TARGET[PE])

        self.broker.side_effect = broker
        self.enter(mode='LIVE', live_confirmed=True)
        initial, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertIn('CE SELL REJECTED', initial['error'])
        start = self.clock.time.return_value
        for elapsed, ce_attempts in ((4, 1), (5, 2), (10, 3), (basket.EXIT_PENDING_TIMEOUT, 3)):
            self.clock.time.return_value = start + elapsed
            pending, = basket.evaluate_and_manage_baskets(self.root, quotes={})
            self.assertEqual((sells.count(PE), sells.count(CE)), (1, ce_attempts))
            self.assertEqual(pending['status'], 'EXIT_PENDING')
        self.assertIn('PE SELL pe-exit is PENDING. Waiting for broker reconciliation', pending['error'])
        self.assertIn('CE RECOVERY_EXHAUSTED: 65 remain after 3 SELL attempts.', pending['error'])

        pe_pending = False
        self.clock.time.return_value += 1
        pending, = basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual((sells.count(PE), sells.count(CE)), (2, 3))
        self.assertEqual((pending['legs']['PE']['quantity'], pending['legs']['CE']['quantity']), (0, 65))

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_active_external_flat_leg_reconciles_and_sells_only_protected_sibling(self, credentials):
        sells = []

        def broker(method, path, client, token, payload=None):
            if path == '/positions':
                return 200, [dict(securityId=sid, exchangeSegment=segment, productType='INTRADAY',
                                  netQty=0 if sid == PE[1] else 65) for segment, sid in (PE, CE)]
            self.assertEqual((method, path), ('POST', '/orders'))
            key = payload['exchangeSegment'], payload['securityId']
            if payload['transactionType'] == 'BUY':
                return 200, fill('buy-' + key[1], 65, ENTRY[key])
            sells.append((key, payload['quantity']))
            return 200, fill('sell-' + key[1], 65, 121)

        self.broker.side_effect = broker
        self.enter(mode='LIVE', live_confirmed=True)
        active, = basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual(active['status'], 'ACTIVE')
        self.assertIn('RECONCILIATION_REQUIRED', active['error'])
        self.assertEqual(sells, [])
        self.clock.time.return_value += manual.AUTO_RETRY_SECONDS
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual((closed['status'], closed['exit_reason']), ('CLOSED', 'EXTERNAL_POSITION_DRIFT'))
        pe = closed['legs']['PE']
        self.assertEqual((pe['status'], pe['quantity'], pe['external_closed_qty'], pe['exit_orders']),
                         ('EXTERNALLY CLOSED', 0, 65, []))
        self.assertEqual(closed['legs']['CE']['realized_pnl'], 65)
        self.assertIsNone(closed['realized_pnl'])
        basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual(sells, [(CE, 65)])

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_two_leg_entry_and_auto_exit_submit_concurrently(self, credentials):
        buy_barrier, sell_barrier = Barrier(2), Barrier(2)
        buy_prices = {'101': 140, '102': 120}
        sell_prices = {'101': 180, '102': 90}

        def broker(method, path, client, token, payload=None):
            if method == 'GET' and path == '/positions':
                return 200, [{'securityId': sid, 'productType': 'MARGIN', 'netQty': 65,
                              'exchangeSegment': 'NSE_FNO'} for sid in buy_prices]
            self.assertEqual((method, path, client, token), ('POST', '/orders', 'client', 'token'))
            buy = payload['transactionType'] == 'BUY'
            saved, = self.saved()
            if buy:
                orders = [leg['entry_order'] for leg in saved['legs'].values()]
                self.assertEqual(saved['status'], 'ENTRY_PENDING')
                buy_barrier.wait(3)
            else:
                orders = [leg['exit_orders'][0] for leg in saved['legs'].values()]
                self.assertEqual(saved['status'], 'EXIT_PENDING')
                sell_barrier.wait(3)
            self.assertEqual(len({order['correlation_id'] for order in orders}), 2)
            self.assertIn(payload, [order['request'] for order in orders])
            sid = payload['securityId']
            return 200, fill(payload['transactionType'] + sid, 65,
                             (buy_prices if buy else sell_prices)[sid])

        self.broker.side_effect = broker
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            self.enter(mode='LIVE')
        opened = self.enter(mode='LIVE', live_confirmed=True, product_type='MARGIN',
                            pe_order_type='LIMIT', pe_limit_price=145)
        self.assertEqual(opened['status'], 'ACTIVE')
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            basket.close_basket(opened['id'], root=self.root)
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'TARGET_PROFIT_HIT', 650))
        requests = [call.args[4] for call in self.broker.call_args_list if call.args[0] == 'POST']
        self.assertEqual(len(requests), 4)
        for payload in requests:
            self.assertEqual((payload['exchangeSegment'], payload['quantity'], payload['productType'],
                              payload['validity']), ('NSE_FNO', 65, 'MARGIN', 'DAY'))
            limit = payload['transactionType'] == 'BUY' and payload['securityId'] == '101'
            self.assertEqual((payload['orderType'], payload['price']), ('LIMIT', 145) if limit else ('MARKET', 0))
        self.assertNotIn('"token"', (self.root / basket.FILE).read_text(encoding='utf-8'))

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_rejected_entry_cancels_sibling_and_unwinds_confirmed_partial_fill(self, credentials):
        def broker(method, path, client, token, payload=None):
            if (method, path) == ('POST', '/orders'):
                if payload['transactionType'] == 'SELL':
                    self.assertEqual((payload['securityId'], payload['quantity']), ('101', 65))
                    return 200, fill('sell-pe', 65, 137)
                if payload['securityId'] == '102':
                    return 400, {'errorMessage': 'rejected'}
                # The open order response could lag a fill until cancellation is reconciled.
                return 200, {'orderId': 'buy-pe', 'orderStatus': 'PENDING'}
            if (method, path) == ('DELETE', '/orders/buy-pe'):
                return 202, {}
            if (method, path) == ('GET', '/orders/buy-pe'):
                return 200, fill('buy-pe', 65, 140)
            if (method, path) == ('GET', '/positions'):
                return 200, [{'securityId': '101', 'productType': 'INTRADAY', 'netQty': 65,
                              'exchangeSegment': 'NSE_FNO'}]
            self.fail((method, path))

        self.broker.side_effect = broker
        opened = self.enter(mode='LIVE', live_confirmed=True)
        self.assertEqual((opened['status'], opened['exit_reason']), ('EXIT_PENDING', 'ENTRY_INCOMPLETE'))
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes={})
        self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                         ('CLOSED', 'ENTRY_INCOMPLETE', -195))
        self.assertFalse(closed['legs']['CE']['exit_orders'])

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_pending_exit_reconciles_timeout_by_correlation_without_resubmission(self, credentials):
        looked_up = []

        def broker(method, path, client, token, payload=None):
            if (method, path) == ('GET', '/positions'):
                return 200, [{'securityId': key[1], 'productType': 'INTRADAY', 'netQty': 65,
                              'exchangeSegment': key[0]} for key in (PE, CE)]
            if method == 'POST' and payload['transactionType'] == 'BUY':
                return 200, fill('BUY' + payload['securityId'], 65,
                                 ENTRY[payload['exchangeSegment'], payload['securityId']])
            if method == 'POST' and payload['securityId'] == PE[1]:
                return 200, fill('SELL101', 65, TARGET[PE])
            if method == 'POST':
                return None, {'error': 'Timeout'}
            if path.startswith('/orders/external/'):
                looked_up.append(path)
                return (404, {}) if len(looked_up) == 1 else (200, fill('SELL102', 65, TARGET[CE]))
            self.fail((method, path))

        self.broker.side_effect = broker
        self.enter(mode='LIVE', live_confirmed=True)
        pending, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual(pending['status'], 'EXIT_PENDING')
        tag = pending['legs']['CE']['exit_orders'][0]['correlation_id']
        pending, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual(pending['status'], 'EXIT_PENDING')
        closed, = basket.evaluate_and_manage_baskets(self.root, quotes=TARGET)
        self.assertEqual((closed['status'], closed['realized_pnl']), ('CLOSED', 650))
        self.assertEqual(looked_up, ['/orders/external/' + tag] * 2)
        self.assertEqual(sum(call.args[0] == 'POST' for call in self.broker.call_args_list), 4)

    @patch('quant_manual_options.time.sleep')
    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_quotes_ignore_previous_trade_after_freshness_window(self, credentials, sleep):
        now = datetime.fromtimestamp(self.clock.time.return_value, manual.IST)
        self.broker.return_value = 200, {'data': {'NSE_FNO': {
            PE[1]: {'last_price': 180, 'last_trade_time': now.strftime('%d/%m/%Y %H:%M:%S')},
            CE[1]: {'last_price': 90, 'last_trade_time': (now - timedelta(minutes=3)).isoformat()},
        }}}
        self.broker.side_effect = None
        self.assertEqual(manual.fetch_market_ltps((PE, CE), fresh_only=True), {PE: 180})
        self.assertEqual(self.broker.call_args.args,
                         ('POST', '/marketfeed/quote', 'client', 'token', {'NSE_FNO': [101, 102]}))

    @patch('quant_ce_pe_basket.fetch_basket_quotes', return_value=TARGET)
    def test_server_loop_monitors_without_ui(self, feed):
        opened = self.enter()
        checked = Event()
        evaluate = basket.evaluate_and_manage_baskets

        def watched(root):
            result = evaluate(root)
            checked.set()
            return result

        with patch('quant_ce_pe_basket.evaluate_and_manage_baskets', side_effect=watched):
            thread = basket.start_basket_monitor(self.root, interval=.02)
            self.assertIs(basket.start_basket_monitor(self.root, interval=.02), thread)
            self.assertTrue(checked.wait(3))
            self.assertTrue(basket.stop_basket_monitor(self.root))
        closed, = basket.load_baskets(self.root)
        self.assertEqual((closed['id'], closed['exit_reason']), (opened['id'], 'TARGET_PROFIT_HIT'))

    @patch('quant_manual_options.fetch_market_ltps')
    @patch('quant_ce_pe_basket.start_basket_monitor')
    def test_paper_page_enters_basket_and_live_mode_requires_confirmation(self, monitor, feed):
        prices = dict(ENTRY)
        prices['IDX_I', '13'] = 24040
        feed.side_effect = lambda keys, **kwargs: {key: prices[key] for key in keys if key in prices}
        app = AppTest.from_string(
            'from quant_ce_pe_basket_ui import render_ce_pe_basket_page\n'
            f'render_ce_pe_basket_page({str(self.lake)!r})', default_timeout=10).run()
        self.assertFalse(app.exception)
        app.radio(key='basket_mode').set_value('LIVE').run()
        self.assertTrue(app.button(key='basket_enter').disabled)
        app.checkbox(key='basket_confirm_live').check().run()
        self.assertFalse(app.button(key='basket_enter').disabled)
        app.radio(key='basket_mode').set_value('PAPER').run()
        app.button(key='basket_enter').click().run()
        self.assertFalse(app.exception)
        opened, = basket.load_baskets(self.root)
        self.assertEqual(opened['status'], 'ACTIVE')
        prices.update(TARGET)
        with patch.object(basket, 'evaluate_and_manage_baskets', side_effect=AssertionError('UI evaluated risk')):
            app.button(key='basket_check').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(basket.load_baskets(self.root)[0]['status'], 'ACTIVE')
        basket.run_risk_cycle(self.root)
        app.button(key='basket_check').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(basket.load_baskets(self.root)[0]['exit_reason'], 'TARGET_PROFIT_HIT')
        self.broker.assert_not_called()

    def test_monitor_holds_matching_marks_during_a_timeout_and_busy_ledger(self):
        opened = self.enter(target_profit_inr=5000)
        with_marks = basket.load_baskets(self.root, quotes=TARGET)
        unavailable = basket.load_baskets(self.root, quotes={})
        changed = basket.load_baskets(self.root, quotes={})
        changed[0]['legs']['PE']['quantity'] = 0
        closed = basket.close_basket(opened['id'], root=self.root, quotes=ENTRY)
        app = AppTest.from_string('from pathlib import Path\nimport streamlit as st\n'
                                  'from quant_ce_pe_basket_ui import _monitor_snapshot\n'
                                  f'st.session_state.observed = _monitor_snapshot(Path({str(self.root)!r}))')
        with patch.object(basket, 'load_baskets', side_effect=[with_marks, unavailable, PublicationBusyError('busy'),
                                                              changed, [closed]]):
            app.run()
            rows, issue = app.session_state.observed
            self.assertIsNone(issue)
            self.assertEqual(rows[0]['net_mtm'], 650)
            app.run()
            rows, issue = app.session_state.observed
            self.assertTrue(rows[0]['held_marks'])
            self.assertEqual((rows[0]['net_mtm'], rows[0]['leg_marks']['PE']['ltp']), (650, 180))
            app.run()
            rows, issue = app.session_state.observed
            self.assertEqual(rows[0]['id'], opened['id'])
            self.assertIn('Ledger busy', issue)
            app.run()
            rows, _ = app.session_state.observed
            self.assertNotIn('net_mtm', rows[0])
            app.run()
            self.assertEqual(app.session_state.observed[0][0]['status'], 'CLOSED')
        self.assertFalse(app.exception)


class BasketBacktestTests(unittest.TestCase):
    days = ('2026-11-18', '2026-11-19', '2026-11-20')
    expiry = '2026-11-23'

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lake = Path(temp.name)
        self.chunks = {}

    def write(self, dataset, name, rows):
        key = f'{dataset}/{name}'
        path = self.lake / key / '2026-11-18.parquet'
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame(rows)
        frame['timestamp'] = pd.to_datetime(frame.timestamp).dt.tz_localize(manual.IST)
        frame.to_parquet(path, index=False)
        self.chunks[key] = dict(status='complete', instrument=name, dataset=dataset,
                                start=self.days[0], end='2026-11-25', path=path.relative_to(self.lake).as_posix())
        (self.lake / 'ingestion_manifest.json').write_text(json.dumps({'chunks': self.chunks}), encoding='utf-8')

    def fixture(self, *, gap_minutes=0, underlying='NIFTY', cycle='WEEK', lot_size=None):
        rows = {side: [] for side in ('CE', 'PE')}
        neighbor = {side: [] for side in rows}
        spot = []
        prices = {
            'CE': [(120, 90, 107, 1), (120, 115, 1, 1), (120, 121, 121, 122)],
            'PE': [(140, 180, 155, 1), (140, 135, 1, 1), (140, 141, 142, 141)],
        }
        for day_index, day in enumerate(self.days):
            for minute in range(4):
                ts = f'{day} 09:{20+minute}'
                spot.append(dict(timestamp=ts, close=24000))
                for side in rows:
                    candle = dict(timestamp=ts, strike=24000, open=1, close=prices[side][day_index][minute],
                                  contract_expiry=self.expiry, lot_size=lot_size)
                    if day_index == 0 and minute == 1:
                        rows[side].append(dict(candle, strike=24100, close=999))
                        neighbor[side].append(candle)
                    elif not (day_index == 2 and side == 'PE' and 1 <= minute <= gap_minutes):
                        rows[side].append(candle)
        self.write('index_spot_1m', underlying, spot)
        for side in rows:
            self.write('options_rolling_1m', f'{underlying}_{side}_ATM_{cycle}1', rows[side])
            self.write('options_rolling_1m', f'{underlying}_{side}_ATM-1_{cycle}1', neighbor[side])

    def run_backtest(self, underlying='NIFTY', *, exit_time='09:23', **kwargs):
        return basket.backtest_ce_pe_basket(underlying, self.days[0], self.days[-1],
                                           exit_time=exit_time, lake_root=self.lake, **kwargs)

    def test_multisession_target_stop_and_eod_use_frozen_strikes_and_exact_minutes(self):
        self.fixture()
        result = self.run_backtest()
        ledger, summary = result['ledger'], result['summary']
        self.assertEqual(ledger['Exit Reason'].tolist(), ['TARGET_PROFIT_HIT', 'MAX_LOSS_HIT', 'EOD_EXIT'])
        self.assertEqual(ledger['Exit Time'].tolist(), ['09:21', '09:21', '09:23'])
        self.assertEqual(ledger['CE Strike'].tolist(), [24000, 24000, 24000])
        self.assertEqual(ledger['CE Entry'].tolist(), [120, 120, 120])
        self.assertEqual(ledger['CE Exit'].tolist(), [90, 115, 122])
        self.assertEqual(ledger['PE Entry'].tolist(), [140, 140, 140])
        self.assertEqual(ledger['PE Exit'].tolist(), [180, 135, 141])
        self.assertEqual(ledger['Net P&L (₹)'].tolist(), [650, -650, 195])
        self.assertEqual(result['equity_curve']['Cumulative P&L (₹)'].tolist(), [650, 0, 195])
        self.assertEqual([summary[key] for key in ('Total Sessions', 'Target Hits', 'SL Hits', 'EOD Exits',
                                                   'Win Rate (%)', 'Net P&L (₹)', 'Max Drawdown (₹)', 'Profit Factor')],
                         [3, 1, 1, 1, 66.67, 195, 650, 1.3])
        self.assertEqual(basket.basket_backtest_coverage('NIFTY', lake_root=self.lake)[:2],
                         (pd.Timestamp(self.days[0]).date(), pd.Timestamp(self.days[-1]).date()))

    def test_duplicate_quotes_choose_nearest_paired_expiry_then_highest_volume(self):
        day = self.days[0]
        later_expiry = '2026-11-30'
        self.write('index_spot_1m', 'NIFTY', [dict(timestamp=f'{day} 09:21', close=24000)])

        def quote(minute, close, volume, expiry=self.expiry):
            return dict(timestamp=f'{day} 09:{minute}', strike=24000, close=close,
                        contract_expiry=expiry, volume=volume)

        self.write('options_rolling_1m', 'NIFTY_CE_ATM_WEEK1', [
            quote(20, 120, 100), quote(20, 150, 1), quote(20, 200, 1000, later_expiry),
            quote(21, 122, 10), quote(21, 124, 20), quote(21, 250, 1000, later_expiry),
        ])
        self.write('options_rolling_1m', 'NIFTY_PE_ATM_WEEK1', [
            quote(20, 140, 50), quote(20, 220, 1000, later_expiry), quote(21, 141, 100),
        ])
        self.write('options_rolling_1m', 'NIFTY_CE_ATM-1_WEEK1', [quote(21, 126, 55)])
        result = self.run_backtest(exit_time='09:21')
        trade = result['ledger'].iloc[0]
        self.assertEqual(trade[['CE Entry', 'PE Entry', 'CE Exit', 'PE Exit', 'Exit Reason']].tolist(),
                         [120, 140, 126, 141, 'EOD_EXIT'])
        self.assertTrue(result['skipped'].empty)

    def test_missing_quote_is_unresolved_even_if_the_leg_later_reappears(self):
        for gap in (1, 2, 3):
            with self.subTest(gap=gap):
                self.fixture(gap_minutes=gap)
                result = self.run_backtest()
                self.assertEqual(result['ledger']['Date'].tolist(), list(self.days[:2]))
                self.assertEqual(result['skipped'].to_dict('records'),
                                 [{'Date': self.days[-1], 'Reason': 'UNRESOLVED_DATA_GAP'}])

    def test_backtest_prefix_is_invariant_when_later_window_roll_data_arrives(self):
        day = self.days[0]
        stamps = [f'{day} 09:{minute}' for minute in range(20, 28)]

        def publish(length):
            self.write('index_spot_1m', 'NIFTY', [dict(timestamp=stamp, close=24000) for stamp in stamps[:length]])
            for side, prices in (('CE', [120, 122, 200, 201, 202, 203, 205, 210]),
                                 ('PE', [140, 141, 143, 144, 145, 146, 147, 148])):
                self.write('options_rolling_1m', f'NIFTY_{side}_ATM_WEEK1', [
                    dict(timestamp=stamp, close=price, contract_expiry=self.expiry,
                         strike=24100 if side == 'CE' and 2 <= index <= 5 else 24000)
                    for index, (stamp, price) in enumerate(zip(stamps[:length], prices))
                ])

        publish(3)
        prefix_exit = self.run_backtest(exit_time='09:27', target_profit_inr=100)['ledger']
        prefix_gap = self.run_backtest(exit_time='09:27', target_profit_inr=5000)
        publish(len(stamps))
        full_exit = self.run_backtest(exit_time='09:27', target_profit_inr=100)['ledger']
        full_gap = self.run_backtest(exit_time='09:27', target_profit_inr=5000)
        pd.testing.assert_frame_equal(prefix_exit, full_exit)
        trade = full_exit.iloc[0]
        self.assertEqual(trade[['Exit Time', 'Exit Reason', 'CE Exit', 'PE Exit']].tolist(),
                         ['09:21', 'TARGET_PROFIT_HIT', 122, 141])
        pd.testing.assert_frame_equal(prefix_gap['skipped'], full_gap['skipped'])
        self.assertTrue(prefix_gap['ledger'].empty)
        self.assertTrue(full_gap['ledger'].empty)
        self.assertEqual(full_gap['skipped'].to_dict('records'), [{'Date': day, 'Reason': 'UNRESOLVED_DATA_GAP'}])
        self.assertEqual(full_gap['summary']['Unresolved Data Gaps'], 1)

    def test_synthetic_forward_fill_is_not_executable_at_eod(self):
        day = self.days[0]
        self.write('index_spot_1m', 'NIFTY', [dict(timestamp=f'{day} 09:20', close=24000)])
        for side in ('CE', 'PE'):
            self.write('options_rolling_1m', f'NIFTY_{side}_ATM_WEEK1', [
                dict(timestamp=f'{day} 09:{minute}', strike=24000, close=price, contract_expiry=self.expiry,
                     candle_source='synthetic_ffill' if side == 'PE' and minute == 21 else 'observed')
                for minute, price in ((20, 120), (21, 130 if side == 'CE' else 120))
            ])
        result = self.run_backtest(exit_time='09:21')
        self.assertTrue(result['ledger'].empty)
        self.assertEqual(result['skipped'].to_dict('records'), [{'Date': day, 'Reason': 'UNRESOLVED_DATA_GAP'}])

    def test_missing_entry_pair_still_skips_without_using_later_quotes(self):
        day, empty_day = self.days[:2]
        self.write('index_spot_1m', 'NIFTY', [dict(timestamp=f'{date} 09:20', close=24000)
                                             for date in (day, empty_day)])
        for side in ('CE', 'PE'):
            self.write('options_rolling_1m', f'NIFTY_{side}_ATM_WEEK1', [
                dict(timestamp=f'{day} 09:{minute}', strike=24000, close=120, contract_expiry=self.expiry,
                     candle_source='synthetic_ffill' if side == 'PE' and minute == 20 else 'observed')
                for minute in (20, 21)
            ])
        result = self.run_backtest()
        self.assertTrue(result['ledger'].empty)
        self.assertEqual(result['skipped'].to_dict('records'), [{'Date': day, 'Reason': 'Missing entry quote'},
                                                               {'Date': empty_day, 'Reason': 'No option candles'}])

    def test_wider_offsets_use_their_own_stored_entry_strikes(self):
        self.fixture()
        for side, offset, strike, price in (('CE', '+2', 24200, 90), ('PE', '-3', 23850, 70)):
            self.write('options_rolling_1m', f'NIFTY_{side}_ATM{offset}_WEEK1', [
                dict(timestamp=f'{self.days[0]} 09:20', contract_expiry=self.expiry, strike=strike, close=price),
                dict(timestamp=f'{self.days[0]} 09:21', contract_expiry=self.expiry, strike=strike, close=price + 30),
            ])
        result = self.run_backtest(ce_strike_offset=2, pe_strike_offset=-3)
        ledger = result['ledger']
        self.assertEqual(ledger[['CE Strike', 'PE Strike', 'Net P&L (₹)']].iloc[0].tolist(), [24200, 23850, 3900])
        self.assertEqual(result['summary']['Skipped Sessions'], 2)

    def test_fixed_strike_basket_uses_observed_wings_after_a_150_point_move(self):
        day = self.days[0]
        self.write('index_spot_1m', 'NIFTY', [dict(timestamp=f'{day} 09:{minute}', close=spot)
                                             for minute, spot in ((20, 24000), (21, 24100), (22, 24150))])
        for side, entry in (('CE', 120), ('PE', 140)):
            streams = {0: [(20, 24000, entry), (21, 24100, 999), (22, 24150, 999)],
                       -2: [(21, 24000, entry+1)], -3: [(22, 24000, entry+2)]}
            for offset, quotes in streams.items():
                name = f'NIFTY_{side}_{basket.rolling_moneyness(offset)}_WEEK1'
                rows = [dict(timestamp=f'{day} 09:{minute}', strike=strike, close=price, contract_expiry=self.expiry)
                        for minute, strike, price in quotes]
                self.write('options_rolling_1m', name, rows)
        result = self.run_backtest(exit_time='09:22')
        trade = result['ledger'].iloc[0]
        self.assertEqual(trade[['CE Strike', 'PE Strike', 'CE Exit', 'PE Exit', 'Exit Reason']].tolist(),
                         [24000, 24000, 122, 142, 'EOD_EXIT'])
        self.assertEqual(result['summary']['Unresolved Data Gaps'], 0)

    def test_basket_ticket_lists_both_directions_for_both_legs(self):
        self.fixture()
        for side in ('CE', 'PE'):
            for offset in (-3, -2, -1, 1, 2, 3):
                name = f'NIFTY_{side}_{basket.rolling_moneyness(offset)}_WEEK1'
                self.write('options_rolling_1m', name, [dict(timestamp=f'{self.days[0]} 09:20',
                           strike=24000+50*offset, close=120, contract_expiry=self.expiry)])
        app = AppTest.from_string('from quant_ce_pe_basket_ui import render_ce_pe_basket_page\n'
                                  f'render_ce_pe_basket_page({str(self.lake)!r})', default_timeout=10)
        app.session_state['basket_tabs'] = 'Basket Backtest'
        app.run()
        self.assertFalse(app.exception)
        wanted = {'ATM-3', 'ATM-2', 'ATM-1', 'ATM', 'ATM+1', 'ATM+2', 'ATM+3'}
        for side in ('ce', 'pe'):
            selector = app.selectbox(key=f'basket_bt_{side}_NIFTY')
            self.assertEqual(set(selector.options), wanted)
            self.assertEqual(selector.value, 0)

    def test_recorded_expiry_filter_banknifty_lot_metadata_and_charges(self):
        self.expiry = self.days[-1]
        self.fixture(underlying='BANKNIFTY', cycle='MONTH', lot_size=40)
        result = self.run_backtest('BANKNIFTY', lots=2, expiry_days_only=True, include_charges_buffer=True)
        ledger = result['ledger']
        self.assertEqual(ledger['Date'].tolist(), [self.expiry])
        self.assertEqual((ledger.iloc[0]['Qty per Leg'], ledger.iloc[0]['Gross P&L (₹)']), (80, 240))
        summary = result['summary']
        self.assertGreater(summary['Est. Charges (₹)'], 0)
        self.assertAlmostEqual(summary['Net P&L (₹)'], 240 - summary['Est. Charges (₹)'])

    def test_trailing_lock_uses_the_same_combined_threshold_rule(self):
        self.fixture()
        result = self.run_backtest(target_profit_inr=1000, trailing_lock_trigger_inr=300,
                                   trailing_lock_floor_inr=130)
        first = result['ledger'].iloc[0]
        self.assertEqual((first['Exit Reason'], first['Exit Time'], first['Net P&L (₹)']),
                         ('TRAILING_LOCK_HIT', '09:22', 130))
        self.assertEqual(result['summary']['Trailing Lock Hits'], 1)

    def test_historical_max_loss_ignores_charges_at_flat_prices(self):
        day = self.days[0]
        stamps = [f'{day} 09:{minute}' for minute in range(20, 24)]
        self.write('index_spot_1m', 'NIFTY', [dict(timestamp=stamp, close=24000) for stamp in stamps])
        for side in ('CE', 'PE'):
            self.write('options_rolling_1m', f'NIFTY_{side}_ATM_WEEK1',
                       [dict(timestamp=stamp, strike=24000, close=4000, contract_expiry=self.expiry)
                        for stamp in stamps])
        result = self.run_backtest(lots=3, max_loss_inr=300, include_charges_buffer=True)
        trade = result['ledger'].iloc[0]
        self.assertEqual((trade['Exit Reason'], trade['Exit Time'], trade['Gross P&L (₹)']), ('EOD_EXIT', '09:23', 0))
        self.assertLess(trade['Net P&L (₹)'], -300)

    def test_historical_tab_renders_metrics_and_preserves_paper_ticket(self):
        self.fixture()
        app = AppTest.from_string('from quant_ce_pe_basket_ui import render_ce_pe_basket_page\n'
                                  f'render_ce_pe_basket_page({str(self.lake)!r})', default_timeout=10)
        app.session_state['basket_tabs'] = 'Basket Backtest'
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual([tab.label for tab in app.tabs], ['Live / Paper Basket', 'Basket Backtest'])
        self.assertEqual(app.date_input(key='basket_bt_end_NIFTY').value, pd.Timestamp(self.days[-1]).date())
        app.time_input(key='basket_bt_exit').set_value(datetime.strptime('09:27', '%H:%M').time()).run()
        app.button(key='basket_bt_run').click().run()
        self.assertFalse(app.exception)
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics['Total Sessions'], '2')
        self.assertEqual(metrics['Unresolved Data Gaps'], '1')
        self.assertEqual(len(app.dataframe), 2)
        self.assertIn('UNRESOLVED_DATA_GAP', app.dataframe[1].value['Reason'].tolist())
        app.session_state['basket_tabs'] = 'Live / Paper Basket'
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.radio(key='basket_mode').value, 'PAPER')


if __name__ == '__main__':
    unittest.main()
