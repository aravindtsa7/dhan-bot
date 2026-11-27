import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import quant_ce_pe_basket as basket
import quant_manual_options as manual

MASTER = """SEM_EXM_EXCH_ID,SEM_INSTRUMENT_NAME,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_LOT_UNITS,SEM_EXPIRY_DATE,SEM_STRIKE_PRICE,SEM_OPTION_TYPE
NSE,OPTIDX,101,NIFTY-Dec2099-24000-PE,65,2099-12-03,24000,PE
NSE,OPTIDX,102,NIFTY-Dec2099-24100-CE,65,2099-12-03,24100,CE
"""
PE = ('NSE_FNO', '101')
CE = ('NSE_FNO', '102')
ENTRY = {PE: 140, CE: 120}
TARGET = {PE: 180, CE: 90}


def fill(order_id, quantity, price, status='TRADED'):
    return dict(orderId=order_id, orderStatus=status, filledQty=quantity, averageTradedPrice=price)


class BasketTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lake = Path(temp.name)
        self.root = self.lake / 'paper_trades'
        (self.lake / 'api-scrip-master.csv').write_text(MASTER, encoding='utf-8')
        self.addCleanup(basket.stop_basket_monitor, self.root)
        allowed = patch('quant_manual_options._request', side_effect=AssertionError('Unexpected broker request'))
        self.broker = allowed.start()
        self.addCleanup(allowed.stop)

    def enter(self, **kwargs):
        return basket.enter_ce_pe_basket('NIFTY', '2099-12-03', 24100, 24000, lake_root=self.lake,
                                        quotes=ENTRY, **kwargs)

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
        now = datetime.now(manual.IST)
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
        app.button(key='basket_check').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(basket.load_baskets(self.root)[0]['exit_reason'], 'TARGET_PROFIT_HIT')
        self.broker.assert_not_called()


if __name__ == '__main__':
    unittest.main()
