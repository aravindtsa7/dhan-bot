import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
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
        for method in ('get', 'post'):
            mock = patch(f'quant_manual_options.requests.{method}', side_effect=AssertionError('Unexpected HTTP'))
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)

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
    def test_paper_limit_fills_offline_and_market_requires_quote(self, quote):
        with self.assertRaisesRegex(ValueError, 'LTP is unavailable'):
            manual.place_manual_option_order(self.contract, root=self.root)
        position = manual.place_manual_option_order(self.contract, order_type='LIMIT', limit_price=99, root=self.root)
        self.assertEqual(position['entry_price'], 99)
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
        with self.assertRaisesRegex(ValueError, 'insufficient open quantity'):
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

    @patch('quant_manual_options.fetch_market_ltps')
    def test_ticket_atm_pe_buy_exit_and_live_confirmation(self, quotes):
        prices = {('IDX_I', '13'): 24010, ('NSE_FNO', '100'): 100, ('NSE_FNO', '102'): 112}
        quotes.side_effect = lambda keys: {key: prices[key] for key in keys if key in prices}
        app = AppTest.from_string('from quant_paper_ui import render_manual_option_ticket\n'
                                  f'render_manual_option_ticket({str(self.lake)!r})', default_timeout=10).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key='manual_strike_NIFTY_2099-12-01_CE').value, 24000)
        app.selectbox(key='manual_option_type').select('PE').run()
        self.assertEqual(app.button(key='manual_buy').label, 'BUY PE')
        app.button(key='manual_buy').click().run()
        self.assertFalse(app.exception)
        position, = manual.load_manual_positions(self.root)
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


if __name__ == '__main__':
    unittest.main()
