from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import quant_ce_pe_basket as basket
import quant_manual_options as manual
import quant_mcx_options as mcx
from quant_publication import PublicationBusyError, publication_lock

EXPIRY = '2099-12-03'
MASTER = """EXCH_ID,INSTRUMENT,SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,DISPLAY_NAME,LOT_SIZE,SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,PRICE_MULTIPLIER
MCX,OPTFUT,100,CRUDEOIL,CRUDEOIL,CRUDEOIL 03 DEC 8000 CALL,1.0,2099-12-03 23:30:00,8000,CE,
MCX,OPTFUT,101,CRUDEOIL,CRUDEOIL,CRUDEOIL 03 DEC 8000 PUT,1,2099-12-03,8000,PE,
MCX,OPTFUT,102,NATURALGASM,NATGASMINI-03Dec2099-350-PE,,1,2099-12-03,350,PE,
MCX,OPTFUT,103,GOLDM,GOLDM,GoldM 03 DEC 120000 CALL,1,2099-12-03,120000,CE,
MCX,OPTFUT,110,GOLDM,GOLDM,GoldM 03 DEC 120000 PUT,1,2099-12-03,120000,PE,
MCX,OPTFUT,104,COPPER,COPPER-03Dec2099-1100-CE,,1,2099-12-03,1100,CE,
MCX,OPTFUT,105,NEWCOM,NEWCOM-03Dec2099-120-CE,,1,2099-12-03,120,CE,25
MCX,OPTFUT,106,OLDCOM,OLDCOM-03Dec2025-120-CE,,1,2025-12-03,120,CE,25
MCX,OPTIDX,107,OTHER,OTHER-03Dec2099-50-PE,,1,2099-12-03,50,PE,50
NSE,OPTFUT,108,CRUDEOIL,CRUDEOIL-03Dec2099-8000-CE,,10,2099-12-03,8000,CE,
MCX,FUTCOM,109,CRUDEOIL,CRUDEOIL-03Dec2099-FUT,,1,2099-12-03,,,
"""
CE, PE = ('MCX_COMM', '100'), ('MCX_COMM', '101')
ENTRY = {CE: 120, PE: 140}
WIN = {CE: 124, PE: 142}
LOSS = {CE: 117, PE: 138}
SESSION_START = datetime(2026, 11, 27, 9, 20, tzinfo=manual.IST)


def fill(sid, side, qty, price):
    return dict(orderId=side + sid, orderStatus='TRADED', filledQty=qty, averageTradedPrice=price)


class MCXOptionsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lake = Path(temp.name)
        self.root = self.lake / 'paper_trades'
        self.master = self.lake / 'api-scrip-master.csv'
        self.master.write_text(MASTER, encoding='utf-8')
        self.ce = mcx.resolve_mcx_option_contract('CRUDEOIL', EXPIRY, 8000, 'CE', self.master)
        self.pe = mcx.resolve_mcx_option_contract('CRUDEOIL', EXPIRY, 8000, 'PE', self.master)
        clock = patch.object(basket, 'time', wraps=time)
        self.clock = clock.start()
        self.clock.time.return_value = SESSION_START.timestamp()
        self.addCleanup(clock.stop)
        manual_clock = self.enterContext(patch.object(manual, 'time', wraps=time))
        manual_clock.time.side_effect = self.clock.time
        self.enterContext(patch.object(manual, 'watcher_issue', return_value=None))
        self.enterContext(patch.object(manual, '_broker_order_book', return_value=[]))
        self.enterContext(patch.object(manual, '_fresh_entry_quotes', side_effect=lambda keys: dict.fromkeys(keys, 120)))
        broker = patch('quant_manual_options._request', side_effect=AssertionError('Unexpected Dhan request'))
        self.broker = broker.start()
        self.addCleanup(broker.stop)
        for name, value in (('_quote_cache', {False: {}, True: {}}), ('_last_ltps', {})):
            cache = patch.object(mcx, name, value)
            cache.start()
            self.addCleanup(cache.stop)

    def enter_pair(self, **kwargs):
        return mcx.enter_mcx_ce_pe_basket('CRUDEOIL', EXPIRY, 8000, 8000, lake_root=self.lake,
                                         quotes=ENTRY, **kwargs)

    def test_mcx_resolver_filters_optfut_exchange_and_expiry_and_applies_quotation_units(self):
        self.assertEqual(mcx.list_mcx_underlyings(self.master),
                         ['CRUDEOIL', 'NATGASMINI', 'GOLDM', 'COPPER', 'NEWCOM'])
        self.assertEqual(mcx.list_mcx_expiries('CRUDEOIL', self.master), [EXPIRY])
        self.assertEqual(mcx.list_mcx_strikes('CRUDEOIL', EXPIRY, 'PE', self.master), [8000])
        self.assertEqual(self.ce, dict(underlying='CRUDEOIL', security_id='100',
                         trading_symbol='CRUDEOIL 03 DEC 8000 CALL', lot_size=1, pnl_multiplier=100,
                         exchange_segment='MCX_COMM', strike=8000, option_type='CE', expiry=EXPIRY))
        self.assertEqual(mcx.resolve_mcx_option_contract('NATURALGASM', EXPIRY, 350, 'PE',
                                                        self.master)['pnl_multiplier'], 250)
        self.assertEqual(mcx.resolve_mcx_option_contract('GOLDM', EXPIRY, 120000, 'CE',
                                                        self.master)['pnl_multiplier'], 10)
        self.assertEqual(mcx.resolve_mcx_option_contract('NEWCOM', EXPIRY, 120, 'CE',
                                                        self.master)['pnl_multiplier'], 25)
        self.assertIsNone(mcx.resolve_mcx_option_contract('OTHER', EXPIRY, 50, 'PE', self.master))

    def test_compact_master_uses_broker_lot_size_and_full_trading_symbol(self):
        compact = self.lake / 'compact.csv'
        compact.write_text(
            'SEM_EXM_EXCH_ID,SEM_INSTRUMENT_NAME,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_LOT_UNITS,'
            'SEM_EXPIRY_DATE,SEM_STRIKE_PRICE,SEM_OPTION_TYPE,SM_SYMBOL_NAME\n'
            'MCX,OPTFUT,200,SILVERM-03Dec2099-290000-PE,1.0,2099-12-03 23:30:00,290000,PE,SILVERM\n',
            encoding='utf-8')
        contract = mcx.resolve_mcx_option_contract('SILVERM', EXPIRY, 290000, 'PE', compact)
        self.assertEqual((contract['security_id'], contract['lot_size'], contract['pnl_multiplier'],
                          contract['trading_symbol']), ('200', 1, 5, 'SILVERM-03Dec2099-290000-PE'))

    @patch('quant_manual_options.time.sleep')
    @patch('quant_manual_options._credentials', return_value=('client', 'expired'))
    @patch('step6_paper_trader.refresh_access_token', return_value='renewed')
    def test_mcx_ltp_segment_refresh_and_fallback(self, refresh, credentials, sleep):
        self.broker.side_effect = [(401, {}), (200, {'data': {'MCX_COMM': {'100': {'last_price': 120.5}}}}),
                                   (None, {'error': 'ConnectionError'})]
        with patch.object(mcx, 'time') as clock, patch('quant_mcx_options_ui.market_quotes', side_effect=mcx.fetch_mcx_market_ltps):
            clock.monotonic.return_value = 10
            self.assertEqual(mcx.fetch_mcx_option_ltp(100), 120.5)
            refresh.assert_called_once_with('client', 'expired')
            self.assertEqual(self.broker.call_args.args,
                             ('POST', '/marketfeed/ltp', 'client', 'renewed', {'MCX_COMM': [100]}))
            self.assertEqual(mcx.fetch_mcx_option_ltp('100'), 120.5)
            self.assertEqual(self.broker.call_count, 2)
            clock.monotonic.return_value += 1
            self.assertIsNone(mcx.fetch_mcx_option_ltp(100))

    def test_snapshot_reads_committed_mcx_state_while_writer_is_reserved(self):
        mcx.place_mcx_manual_order(self.ce, ltp=120, root=self.root)
        with ThreadPoolExecutor(1) as reader:
            with publication_lock(self.root, mcx.MCX_LEDGER.manual_namespace):
                position, = reader.submit(mcx.load_mcx_manual_positions, self.root).result(timeout=2)
        self.assertEqual(position['status'], 'OPEN')

    def test_monitor_fragments_skip_busy_publication_frames(self):
        app = AppTest.from_string(
            'from quant_ce_pe_basket_ui import _render_monitor\n'
            'from quant_mcx_options_ui import _basket_monitor, _manual_monitor\n'
            'from quant_paper_ui import _render_manual_positions\n'
            f'root = {str(self.root)!r}\n'
            '_manual_monitor(root, False)\n_basket_monitor(root, False)\n'
            '_render_manual_positions(root, False)\n_render_monitor(root, False)\n')
        busy = PublicationBusyError('Publication busy')
        with patch.object(manual, 'load_manual_positions', side_effect=busy), patch.object(
                basket, 'load_baskets', side_effect=busy):
            app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.warning)

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_monitors_share_live_and_last_known_watcher_quotes(self, credentials):
        mcx.place_mcx_manual_order(self.ce, ltp=120, target_profit=250, root=self.root)
        mcx.place_mcx_manual_order(self.pe, ltp=140, root=self.root)
        self.enter_pair()
        self.broker.side_effect = [
            (200, {'data': {'MCX_COMM': {'100': {'last_price': 121}, 101: {'last_price': 140}}}}),
            (200, {'data': {'MCX_COMM': {100: {'last_price': 122}, '101': {'last_price': 141}}}}),
            (429, {}),
            (200, {'data': {'MCX_COMM': {'100': {'last_price': 124}, '101': {'last_price': 142}}}}),
        ]
        app = AppTest.from_string(
            'from quant_mcx_options_ui import _basket_monitor, _manual_monitor\n'
            f'_manual_monitor({str(self.root)!r}, False)\n_basket_monitor({str(self.root)!r}, False)\n')

        def marks(label):
            self.assertFalse(app.exception)
            return [metric.value for metric in app.metric if metric.label == label]

        with patch.object(mcx, 'time') as clock, patch('quant_mcx_options_ui.market_quotes', side_effect=mcx.fetch_mcx_market_ltps):
            clock.monotonic.return_value = 10
            app.run()
            self.assertEqual(marks('Live LTP'), ['₹121.00', '₹140.00'])
            self.assertEqual(marks('CE Entry vs LTP'), ['₹120.00 → ₹121.00'])
            self.assertEqual(self.broker.call_count, 1)
            self.assertEqual(set(self.broker.call_args.args[-1]['MCX_COMM']), {100, 101})
            self.assertEqual(basket._shared_watch_quotes(self.root), {CE: 121, PE: 140})
            self.assertEqual(self.broker.call_count, 1)

            clock.monotonic.return_value += 1
            quotes = basket._shared_watch_quotes(self.root)
            mcx.evaluate_and_manage_mcx_manual(self.root, quotes=quotes)
            mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=quotes)
            app.run()
            self.assertEqual(marks('Live LTP'), ['₹122.00', '₹141.00'])
            self.assertEqual(marks('PE Entry vs LTP'), ['₹140.00 → ₹141.00'])
            self.assertEqual(self.broker.call_count, 2)

            clock.monotonic.return_value += 1
            quotes = basket._shared_watch_quotes(self.root)
            self.assertEqual(quotes, {})
            mcx.evaluate_and_manage_mcx_manual(self.root, quotes=quotes)
            mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=quotes)
            app.run()
            self.assertEqual(marks('Live LTP'), ['₹122.00', '₹141.00'])
            self.assertEqual(marks('CE Entry vs LTP'), ['₹120.00 → ₹122.00'])
            self.assertEqual(self.broker.call_count, 3)

            clock.monotonic.return_value += 1
            quotes = basket._shared_watch_quotes(self.root)
            closed, unwatched = mcx.evaluate_and_manage_mcx_manual(self.root, quotes=quotes)
            pair, = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=quotes)
            self.assertEqual((closed['status'], closed['exit_reason']), ('CLOSED', 'TARGET_PROFIT_HIT'))
            self.assertEqual(unwatched['status'], 'OPEN')
            self.assertEqual((pair['status'], pair['exit_reason']), ('CLOSED', 'TARGET_PROFIT_HIT'))

    def test_paper_single_leg_thresholds_and_market_ledgers_are_isolated(self):
        ce = mcx.place_mcx_manual_order(self.ce, ltp=120, target_profit=250, root=self.root)
        pe = mcx.place_mcx_manual_order(self.pe, 2, ltp=140, stop_loss=8, sl_tp_unit='POINTS', root=self.root)
        self.assertEqual([p['quantity'] for p in (ce, pe)], [1, 2])
        mcx.update_mcx_manual_targets(pe['id'], stop_loss=5, root=self.root)
        open_pe = mcx.load_mcx_manual_positions(self.root, quotes={PE: 137})[1]
        self.assertEqual(open_pe['unrealized_pnl'], -600)
        closed = mcx.evaluate_and_manage_mcx_manual(self.root, quotes={CE: 123, PE: 135})
        self.assertEqual([(p['exit_reason'], p['realized_pnl']) for p in closed],
                         [('TARGET_PROFIT_HIT', 300), ('STOP_LOSS_HIT', -1000)])
        self.assertEqual([row['exit_reason'] for row in mcx.load_mcx_manual_orders(self.root) if row['side'] == 'SELL'],
                         ['STOP_LOSS_HIT', 'TARGET_PROFIT_HIT'])
        self.assertTrue((self.root / mcx.MCX_LEDGER.positions).is_file())
        self.assertTrue((self.root / mcx.MCX_LEDGER.orders).is_file())
        self.assertFalse((self.root / manual.POSITIONS).exists())
        self.assertFalse((self.root / manual.ORDERS).exists())
        self.broker.assert_not_called()

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_single_legs_sell_contract_counts_and_book_broker_prices(self, credentials):
        holdings = [{'securityId': key[1], 'exchangeSegment': key[0], 'productType': 'INTRADAY', 'netQty': 2}
                    for key in (CE, PE)]
        actual = {CE: 123.5, PE: 134.5}

        def broker(method, path, client, token, payload=None):
            if (method, path) == ('GET', '/positions'):
                return 200, holdings
            self.assertEqual((method, path), ('POST', '/orders'))
            key = payload['exchangeSegment'], payload['securityId']
            self.assertIn(key, ENTRY)
            self.assertEqual(payload['quantity'], 2)
            side = payload['transactionType']
            return 200, fill(key[1], side, 2, (ENTRY if side == 'BUY' else actual)[key])

        self.broker.side_effect = broker
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            mcx.place_mcx_manual_order(self.ce, mode='LIVE', root=self.root)
        mcx.place_mcx_manual_order(self.ce, 2, mode='LIVE', live_confirmed=True, target_profit=500, root=self.root)
        mcx.place_mcx_manual_order(self.pe, 2, mode='LIVE', live_confirmed=True, stop_loss=5,
                                   sl_tp_unit='POINTS', root=self.root)
        closed = mcx.evaluate_and_manage_mcx_manual(self.root, quotes={CE: 123, PE: 135})
        self.assertEqual([(p['exit_reason'], p['realized_pnl'], p['status']) for p in closed],
                         [('TARGET_PROFIT_HIT', 700, 'CLOSED'), ('STOP_LOSS_HIT', -1100, 'CLOSED')])
        self.assertEqual(sum(c.args[0] == 'POST' for c in self.broker.call_args_list), 4)

    def test_paper_basket_target_and_loss_close_both_legs_together(self):
        for quotes, reason, pnl in ((WIN, 'TARGET_PROFIT_HIT', 600), (LOSS, 'MAX_LOSS_HIT', -500)):
            with self.subTest(reason=reason):
                opened = self.enter_pair()
                self.assertEqual(opened['status'], 'ACTIVE')
                self.assertTrue(all(leg['quantity'] == 1 for leg in opened['legs'].values()))
                closed = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=quotes)[-1]
                self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                                 ('CLOSED', reason, pnl))
                self.assertTrue(all(leg['quantity'] == 0 for leg in closed['legs'].values()))
        self.assertTrue((self.root / mcx.MCX_LEDGER.baskets).is_file())
        self.assertFalse((self.root / basket.FILE).exists())
        self.broker.assert_not_called()

    def test_mcx_charges_buffer_uses_premium_turnover_for_both_legs(self):
        self.enter_pair(target_profit_inr=550, include_charges_buffer=True)
        marked, = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=WIN)
        self.assertEqual((marked['status'], marked['gross_mtm']), ('ACTIVE', 600))
        self.assertAlmostEqual(marked['estimated_charges'], 133.41)
        closed, = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes={CE: 126, PE: 142})
        self.assertEqual(closed['exit_reason'], 'TARGET_PROFIT_HIT')
        self.assertAlmostEqual(closed['realized_pnl'], 800 - closed['estimated_charges'])

    def test_mcx_baskets_use_configured_and_default_eod_times_in_ist(self):
        with self.assertRaisesRegex(ValueError, 'HH:MM'):
            self.enter_pair(eod_exit_time='invalid')
        self.assertEqual(self.enter_pair(eod_exit_time='22:45')['eod_exit_time'], '22:45')
        self.assertEqual(self.enter_pair()['eod_exit_time'], '23:15')
        self.clock.time.return_value = SESSION_START.replace(hour=22, minute=45).timestamp()
        custom, default = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=ENTRY)
        self.assertEqual((custom['status'], custom['exit_reason'], default['status']), ('CLOSED', 'EOD_EXIT', 'ACTIVE'))
        self.clock.time.return_value = SESSION_START.replace(hour=23, minute=15).timestamp()
        _, default = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=ENTRY)
        self.assertEqual((default['status'], default['exit_reason']), ('CLOSED', 'EOD_EXIT'))

    def test_three_lot_goldm_manual_and_basket_ignore_fee_only_loss(self):
        gold = mcx.resolve_mcx_option_contract('GOLDM', EXPIRY, 120000, 'CE', self.master)
        ce, pe = ('MCX_COMM', gold['security_id']), ('MCX_COMM', '110')
        flat = {ce: 12000, pe: 12000}
        with patch('quant_manual_options.time.time', return_value=2_000_000_000.0) as clock:
            self.clock.time.side_effect = clock
            mcx.place_mcx_manual_order(gold, 3, ltp=12000, stop_loss=300, include_charges_buffer=True, root=self.root)
            mcx.enter_mcx_ce_pe_basket('GOLDM', EXPIRY, 120000, 120000, 3, lake_root=self.lake,
                                      max_loss_inr=300, include_charges_buffer=True, quotes=flat)
            self.assertGreater(mcx.estimate_mcx_option_charges(gold, 12000, 12000, 3), 300)
            for age in (0.5, 2.1):
                clock.return_value = 2_000_000_000.0 + age
                single, = mcx.evaluate_and_manage_mcx_manual(self.root, quotes=flat)
                pair, = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=flat)
                self.assertEqual((single['status'], single['unrealized_pnl']), ('OPEN', 0))
                self.assertEqual((pair['status'], pair['gross_mtm']), ('ACTIVE', 0))
                self.assertLess(pair['net_mtm'], -300)
            lower = {ce: 11990, pe: 12000}
            single, = mcx.evaluate_and_manage_mcx_manual(self.root, quotes=lower)
            pair, = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=lower)
            self.assertEqual((single['exit_reason'], single['realized_pnl']), ('STOP_LOSS_HIT', -300))
            self.assertEqual((pair['exit_reason'], pair['gross_realized_pnl']), ('MAX_LOSS_HIT', -300))

    def test_mcx_brokerage_is_flat_per_executed_order_at_any_lot_count(self):
        ce = mcx.resolve_mcx_option_contract('GOLDM', EXPIRY, 120000, 'CE', self.master)
        pe = mcx.resolve_mcx_option_contract('GOLDM', EXPIRY, 120000, 'PE', self.master)
        for qty, expected in ((1, 47.20), (3, 47.21)):
            # Three lots add one paisa in premium turnover fees.
            ce_cost = mcx.estimate_mcx_option_charges(ce, .50, .50, qty)
            pe_cost = mcx.estimate_mcx_option_charges(pe, .50, .50, qty)
            self.assertEqual(ce_cost, expected)
            self.assertAlmostEqual(ce_cost + pe_cost, 2 * expected)
        self.assertEqual(mcx.estimate_mcx_option_charges(ce, .50, .50, 3, extra_exits=1), 70.81)

    @patch('quant_manual_options._credentials', return_value=('client', 'token'))
    def test_live_basket_buys_and_auto_sells_both_legs_concurrently(self, credentials):
        buys, sells = Barrier(2), Barrier(2)
        exit_prices = WIN

        def broker(method, path, client, token, payload=None):
            if (method, path) == ('GET', '/positions'):
                return 200, [{'securityId': key[1], 'exchangeSegment': key[0], 'productType': 'MARGIN',
                              'netQty': 2} for key in (CE, PE)]
            self.assertEqual((method, path), ('POST', '/orders'))
            self.assertEqual((payload['exchangeSegment'], payload['quantity'], payload['productType']),
                             ('MCX_COMM', 2, 'MARGIN'))
            key = payload['exchangeSegment'], payload['securityId']
            side = payload['transactionType']
            (buys if side == 'BUY' else sells).wait(3)
            return 200, fill(key[1], side, 2, (ENTRY if side == 'BUY' else exit_prices)[key])

        self.broker.side_effect = broker
        with self.assertRaisesRegex(ValueError, 'Confirm Live'):
            self.enter_pair(mode='LIVE')
        for exit_prices, reason, pnl in ((WIN, 'TARGET_PROFIT_HIT', 1200), (LOSS, 'MAX_LOSS_HIT', -1000)):
            with self.subTest(reason=reason):
                self.enter_pair(lots=2, mode='LIVE', live_confirmed=True, product_type='MARGIN')
                closed = mcx.evaluate_and_manage_mcx_baskets(self.root, quotes=exit_prices)[-1]
                self.assertEqual((closed['status'], closed['exit_reason'], closed['realized_pnl']),
                                 ('CLOSED', reason, pnl))
                self.assertEqual({leg['exit_orders'][0]['filled_qty'] for leg in closed['legs'].values()}, {2})
        self.assertEqual(sum(c.args[0] == 'POST' for c in self.broker.call_args_list), 8)

    def test_shared_watcher_runs_both_mcx_books_without_streamlit(self):
        mcx.place_mcx_manual_order(self.ce, ltp=120, target_profit=250, root=self.root)
        self.enter_pair()
        done = Event()
        evaluate = mcx.evaluate_and_manage_mcx_manual

        def check(root, **kwargs):
            result = evaluate(root, **kwargs)
            if result[0]['status'] == 'CLOSED':
                done.set()
            return result

        with patch('quant_manual_options.fetch_market_ltps', return_value=WIN) as feed, patch(
                'quant_mcx_options.evaluate_and_manage_mcx_manual', side_effect=check):
            basket.start_basket_monitor(self.root)
            try:
                self.assertTrue(done.wait(4))
            finally:
                self.assertTrue(basket.stop_basket_monitor(self.root))
            feed.assert_called_once_with({CE, PE})
        self.assertEqual(mcx.load_mcx_manual_positions(self.root)[0]['status'], 'CLOSED')
        self.assertEqual(mcx.load_mcx_baskets(self.root)[0]['status'], 'CLOSED')

    @patch('quant_mcx_options_ui.market_quotes')
    @patch('quant_ce_pe_basket.start_basket_monitor')
    def test_mcx_tabs_paper_orders_and_live_confirmation(self, monitor, feed):
        feed.side_effect = lambda keys, **kwargs: {key: ENTRY[key] for key in keys if key in ENTRY}
        app = AppTest.from_string('from quant_mcx_options_ui import render_mcx_options_page\n'
                                  f'render_mcx_options_page({str(self.lake)!r})', default_timeout=15).run()
        self.assertFalse(app.exception)
        self.assertEqual([tab.label for tab in app.tabs], ['MCX Manual (Single CE / PE)', 'MCX CE-PE Basket'])
        app.radio(key='mcx_manual_mode').set_value('LIVE').run()
        self.assertTrue(app.button(key='mcx_manual_buy').disabled)
        app.radio(key='mcx_manual_mode').set_value('PAPER').run()
        app.button(key='mcx_manual_buy').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(mcx.load_mcx_manual_positions(self.root)[0]['mode'], 'PAPER')
        app.session_state['mcx_option_tabs'] = 'MCX CE-PE Basket'
        app.run()
        app.button(key='mcx_basket_enter').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(mcx.load_mcx_baskets(self.root)[0]['status'], 'ACTIVE')
        self.broker.assert_not_called()


if __name__ == '__main__':
    unittest.main()
