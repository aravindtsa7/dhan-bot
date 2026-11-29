"""Streamlit tabs for CE + PE execution and historical simulation."""
from datetime import time, timedelta
import math
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

import quant_ce_pe_basket as basket
import quant_manual_options as manual
from quant_paper_ui import _manual_quotes, rupees
from quant_publication import PublicationBusyError
from quant_run_data import lake_cache_signature

CONFIRM_KEY = 'basket_confirm_live'


def _reset_confirmation():
    st.session_state.pop(CONFIRM_KEY, None)


def _legs(lake_root, underlying, expiry, strikes, last_spot):
    columns = st.columns(2)
    legs = {}
    for side, column in zip(basket.SIDES, columns):
        with column.container(border=True):
            st.markdown(f'#### {side} Leg')
            options = strikes[side]
            key = f'basket_strike_{side}_{underlying}_{expiry}'
            if options and st.session_state.get(key) not in options:
                st.session_state[key] = (min(options, key=lambda strike: abs(strike - last_spot))
                                         if last_spot else options[len(options) // 2])
            strike = st.selectbox(f'{side} Strike', options, key=key, disabled=not options,
                                  format_func=lambda price: f'{price:,.2f}'.rstrip('0').rstrip('.'))
            contract = manual.resolve_option_contract(underlying, expiry, strike, side, lake_root=lake_root) if strike else None
            kind = st.selectbox('Order Type', ('MARKET', 'LIMIT'), key=f'basket_type_{side}')
            limit = st.number_input('Limit Price', min_value=0.0, step=.05, format='%.2f',
                                    key=f'basket_limit_{side}', disabled=kind != 'LIMIT')
            legs[side] = dict(contract=contract, strike=strike, kind=kind, limit=limit, column=column)
    return legs


def _render_builder(lake_root, root, *, has_live):
    st.subheader('2-Leg Basket Builder')
    mode = st.radio('Execution Mode', ('PAPER', 'LIVE'), horizontal=True, key='basket_mode',
                    format_func={'PAPER': 'PAPER (Virtual)', 'LIVE': 'LIVE (Real Dhan Order)'}.get,
                    on_change=_reset_confirmation)
    confirmed = False
    if mode == 'LIVE' or has_live:
        confirmed = st.checkbox('Confirm Live Real-Money Orders', key=CONFIRM_KEY,
                                help='LIVE entry authorizes orders for both legs and automatic square-off under the rules below.')

    underlying_col, expiry_col, lots_col, product_col = st.columns(4)
    underlying = underlying_col.selectbox('Underlying', list(manual.UNDERLYINGS), key='basket_underlying')
    expiries = manual.list_option_expiries(underlying, lake_root=lake_root)
    expiry = expiry_col.selectbox('Expiry', expiries, key=f'basket_expiry_{underlying}', disabled=not expiries)
    lots = lots_col.number_input('Lots', min_value=1, value=1, step=1, key='basket_lots')
    product = product_col.selectbox('Product', ('INTRADAY', 'MARGIN'), key='basket_product')
    if not expiry:
        st.info('No upcoming contracts in the local scrip master for this underlying.')

    strikes = {side: manual.list_option_strikes(underlying, expiry, side, lake_root=lake_root) if expiry else []
               for side in basket.SIDES}
    spot_key = ('IDX_I', str(manual.UNDERLYINGS[underlying][1]))
    refresh = st.button('Refresh Leg LTP', key='basket_quote_refresh', disabled=not expiry)
    last_spot = _manual_quotes([spot_key], refresh=refresh)[spot_key] if expiry else None
    legs = _legs(lake_root, underlying, expiry, strikes, last_spot)
    keys = [(leg['contract']['exchange_segment'], leg['contract']['security_id'])
            for leg in legs.values() if leg['contract']]
    quotes = _manual_quotes(keys, refresh=refresh)
    for leg in legs.values():
        if contract := leg['contract']:
            ltp = quotes[(contract['exchange_segment'], contract['security_id'])]
            leg['column'].caption(f"{contract['trading_symbol']} · Lot size {contract['lot_size']} · Live LTP {rupees(ltp)}")

    st.markdown('#### Risk & Auto-Exit Rules')
    target_col, loss_col, eod_col = st.columns(3)
    target = target_col.number_input('Target Profit (₹)', min_value=0.01, value=500.0, step=50.0,
                                    key='basket_target')
    loss = loss_col.number_input('Max Stop Loss (₹)', min_value=0.0, value=500.0, step=50.0,
                                key='basket_loss', help='Zero disables the combined stop loss.')
    eod = eod_col.time_input('EOD Exit (IST)', value=time.fromisoformat(basket.EQUITY_EOD_EXIT_TIME),
                             step=60, key='basket_eod_exit')
    trail_col, buffer_col = st.columns(2)
    trailing = trail_col.checkbox('Trailing Profit Lock', key='basket_trailing')
    buffer = buffer_col.checkbox('Deduct Est. Brokerage/Taxes Buffer', key='basket_charges',
                                 help='Target and trailing profit lock use net MTM. Max stop loss uses gross MTM.')
    trigger = floor = None
    if trailing:
        trigger_col, floor_col = st.columns(2)
        trigger = trigger_col.number_input('Lock Trigger (₹)', min_value=0.01, value=300.0, step=50.0,
                                          key='basket_trail_trigger')
        floor = floor_col.number_input('Lock Floor (₹)', min_value=0.0, value=100.0, step=50.0,
                                      key='basket_trail_floor')
    if mode == 'LIVE':
        st.caption('LIVE legs can fill independently. The monitor reconciles both orders and unwinds incomplete entries.')
    elif any(leg['kind'] == 'LIMIT' for leg in legs.values()):
        st.caption('PAPER enters both legs when both quotes are available and any limit is immediately fillable.')
    disabled = (any(not leg['contract'] or (leg['kind'] == 'LIMIT' and not leg['limit']) for leg in legs.values())
                or (mode == 'LIVE' and not confirmed))
    if st.button('Enter PE + CE Basket & Start Auto-Target', type='primary', width='stretch',
                 key='basket_enter', disabled=disabled):
        try:
            opened = basket.enter_ce_pe_basket(
                underlying, expiry, legs['CE']['strike'], legs['PE']['strike'], lots, product,
                ce_order_type=legs['CE']['kind'], pe_order_type=legs['PE']['kind'],
                ce_limit_price=legs['CE']['limit'], pe_limit_price=legs['PE']['limit'],
                target_profit_inr=target, max_loss_inr=loss, trailing_lock_trigger_inr=trigger,
                trailing_lock_floor_inr=floor, include_charges_buffer=buffer, mode=mode,
                eod_exit_time=eod.strftime('%H:%M'),
                live_confirmed=confirmed, root=root, lake_root=lake_root)
            basket.start_basket_monitor(root)
        except (ValueError, OSError) as exc:
            st.warning(str(exc))
        else:
            st.session_state['basket_notice'] = f"{opened['underlying']} basket · {opened['status'].replace('_', ' ')}"
            st.session_state['basket_reset_confirmation'] = mode == 'LIVE'
            st.rerun()
    return confirmed


def _render_basket(item, root, confirmed):
    with st.container(border=True):
        state = 'ACTIVE / WATCHING' if item['status'] == 'ACTIVE' else item['status'].replace('_', ' ')
        st.markdown(f"#### {item['underlying']} · {item['expiry']} · {item['mode']}")
        st.badge(state, color='green' if item['status'] == 'ACTIVE' else 'orange')
        st.caption(f"EOD square-off at {item['eod_exit_time']} IST")
        if item.get('error'):
            st.warning(item['error'])
        marks = item.get('leg_marks', {})
        cols = st.columns(3)
        for side, col in zip(basket.SIDES, cols):
            leg = item['legs'][side]
            mark = marks.get(side, {})
            col.metric(f'{side} Entry vs LTP', f"{rupees(leg['entry_price'])} → {rupees(mark.get('ltp'))}",
                       delta=rupees(mark['pnl']) if mark.get('pnl') is not None else None)
            col.caption(f"{leg['trading_symbol']} · Open qty {leg['quantity']} · {leg['status']}")
        mtm = item.get('net_mtm')
        cols[2].metric('Combined Net MTM (₹)', rupees(mtm))
        if item['include_charges_buffer'] and item.get('estimated_charges') is not None:
            cols[2].caption(f"Estimated charge buffer {rupees(item['estimated_charges'])}")
            cols[2].caption(f"Gross MTM for max loss {rupees(item['gross_mtm'])}")
        target = item['target_profit_inr']
        st.progress(min(1.0, max(0.0, (mtm or 0) / target)),
                    text=f"Target {rupees(target)} · Max loss {rupees(item['max_loss_inr'])}")
        if item['trailing_armed']:
            st.caption(f"Trailing lock armed at a {rupees(item['trailing_lock_floor_inr'])} floor.")
        if item.get('checked_at'):
            st.caption(f"Last quote batch {item['checked_at']}")
        if item['status'] == 'ACTIVE' and mtm is None:
            st.caption('Waiting for a current quote for both legs.')
        if item.get('exit_reason'):
            st.caption(f"Square-off reason · {item['exit_reason']}")
        if st.button('Square Off Both Legs Now', key=f"basket_close_{item['id']}",
                     disabled=item['mode'] == 'LIVE' and not confirmed):
            try:
                result = basket.close_basket(item['id'], root=root, live_confirmed=confirmed)
            except (ValueError, OSError) as exc:
                st.warning(str(exc))
            else:
                st.session_state['basket_notice'] = f"{result['underlying']} basket · {result['status'].replace('_', ' ')}"
                st.session_state['basket_reset_confirmation'] = item['mode'] == 'LIVE'
                st.rerun()


@st.fragment(run_every='1s')
def _render_monitor(root, confirmed):
    with st.container(border=True, key='basket_monitor'):
        st.subheader('Live Basket Monitor')
        try:
            items = basket.load_baskets(root)
            active = [item for item in items if item['status'] not in basket.DONE]
            running, error = basket.basket_monitor_status(root)
            if error:
                st.warning(error)
            elif active:
                st.caption('Server monitor running · 1-second checks' if running else 'Server monitor stopped')
            if st.button('Refresh & Check Target Now', key='basket_check', disabled=not active):
                items = basket.evaluate_and_manage_baskets(root)
                active = [item for item in items if item['status'] not in basket.DONE]
            if not active:
                st.info('No active baskets.')
            for item in active:
                _render_basket(item, root, confirmed)
            history = []
            for item in reversed(items):
                if item['status'] not in basket.DONE:
                    continue
                row = {'Closed at (IST)': item['closed_at'], 'Underlying': item['underlying'],
                       'Mode': item['mode'], 'Status': item['status']}
                for side in basket.SIDES:
                    leg = item['legs'][side]
                    row[f'{side} strike'] = leg['strike']
                    row[f'{side} entry'] = leg['entry_price']
                    row[f'{side} exit'] = leg['exit_price']
                history.append(dict(row, **{'Exit Reason': item['exit_reason'], 'Realized P&L (₹)': item['realized_pnl']}))
            st.markdown('#### Closed Baskets History')
            if history:
                st.dataframe(pd.DataFrame(history), hide_index=True, width='stretch')
            else:
                st.info('No completed baskets yet.')
        except PublicationBusyError:
            return
        except (ValueError, OSError) as exc:
            st.warning(f'Basket ledger unavailable · {exc}')


def _render_live(lake_root):
    root = Path(lake_root) / 'paper_trades'
    if st.session_state.pop('basket_reset_confirmation', False):
        _reset_confirmation()
    if notice := st.session_state.pop('basket_notice', None):
        st.info(notice)
    confirmed = False
    with st.container(border=True, key='basket_builder'):
        try:
            has_live = any(item['mode'] == 'LIVE' and item['status'] not in basket.DONE
                           for item in basket.load_baskets(root))
            confirmed = _render_builder(lake_root, root, has_live=has_live)
        except (ValueError, OSError) as exc:
            st.warning(f'Basket builder unavailable · {exc}')
    _render_monitor(root, confirmed)


@st.cache_data(show_spinner=False, ttl=120)
def _backtest_coverage(lake_root, underlying, revision):
    return basket.basket_backtest_coverage(underlying, lake_root=lake_root)


def _backtest_results(result, label):
    summary = result['summary']
    st.caption(label)
    for labels in (('Total Sessions', 'Target Hits', 'SL Hits', 'Trailing Lock Hits', 'EOD Exits'),
                   ('Win Rate (%)', 'Gross P&L (₹)', 'Est. Charges (₹)', 'Net P&L (₹)'),
                   ('Max Drawdown (₹)', 'Profit Factor', 'Unresolved Data Gaps', 'Skipped Sessions')):
        for cell, name in zip(st.columns(len(labels)), labels):
            value = summary[name]
            if '₹' in name:
                display = rupees(value)
            elif value is None:
                display = 'N/A'
            elif name == 'Win Rate (%)':
                display = f'{value:.2f}%'
            elif name == 'Profit Factor':
                display = '∞' if math.isinf(value) else f'{value:.2f}'
            else:
                display = str(value)
            cell.metric(name, display)
    if result['ledger'].empty:
        st.info('No completed exits for this selection.')
    else:
        equity = result['equity_curve'].assign(Date=lambda frame: pd.to_datetime(frame['Date']))
        chart, exits = st.columns([2, 1])
        with chart:
            st.markdown('#### Cumulative P&L')
            st.line_chart(equity, x='Date', y='Cumulative P&L (₹)', color='#22d3ee')
        with exits:
            st.markdown('#### Exit Reason Breakdown')
            counts = {'Target Hit': summary['Target Hits'], 'SL Hit': summary['SL Hits'],
                      'EOD Exit': summary['EOD Exits'], 'Trailing Lock': summary['Trailing Lock Hits']}
            st.bar_chart(pd.Series(counts, name='Sessions'), horizontal=True, color='#22d3ee')
        st.markdown('#### Trade Ledger')
        st.dataframe(result['ledger'], hide_index=True, width='stretch')
    if not result['skipped'].empty:
        with st.expander('Skipped Sessions'):
            st.dataframe(result['skipped'], hide_index=True, width='stretch')


def _render_backtest(lake_root):
    with st.container(border=True, key='basket_backtest'):
        st.subheader('Historical Basket Backtest')
        underlying = st.selectbox('Underlying', list(manual.UNDERLYINGS), key='basket_bt_underlying')
        try:
            coverage = _backtest_coverage(str(lake_root), underlying, lake_cache_signature(lake_root))
        except (ValueError, OSError, duckdb.Error) as exc:
            st.warning(f'Unable to read historical basket coverage · {exc}')
            return
        if coverage is None:
            st.info(f'No shared spot and paired option history for {underlying} in the local lake.')
            return
        earliest, latest, offsets = coverage
        dates = st.columns(2)
        start = dates[0].date_input('Start Date', max(earliest, latest - timedelta(days=29)),
                                    min_value=earliest, max_value=latest, key=f'basket_bt_start_{underlying}')
        end = dates[1].date_input('End Date', latest, min_value=earliest, max_value=latest,
                                  key=f'basket_bt_end_{underlying}')
        entries = st.columns(2)
        entry = entries[0].time_input('Entry Time', time(9, 20), step=timedelta(minutes=1), key='basket_bt_entry')
        exit_at = entries[1].time_input('EOD Exit Time', time(15, 15), step=timedelta(minutes=1), key='basket_bt_exit')
        ce_choices = sorted(value for value in offsets['CE'] if value >= 0)
        pe_choices = sorted((value for value in offsets['PE'] if value <= 0), reverse=True)
        a, b, c = st.columns(3)
        ce = a.selectbox('CE Offset (ATM+n)', ce_choices, key=f'basket_bt_ce_{underlying}',
                         format_func=lambda value: f'ATM{value:+}' if value else 'ATM')
        pe = b.selectbox('PE Offset (ATM-n)', pe_choices, key=f'basket_bt_pe_{underlying}',
                         format_func=lambda value: f'ATM{value:+}' if value else 'ATM')
        lots = c.number_input('Lots', min_value=1, value=1, step=1, key='basket_bt_lots')
        a, b = st.columns(2)
        target = a.number_input('Target Profit (₹)', min_value=0.01, value=500.0, step=50.0, key='basket_bt_target')
        loss = b.number_input('Max Stop Loss (₹)', min_value=0.0, value=500.0, step=50.0,
                              key='basket_bt_loss', help='Zero disables the combined stop loss.')
        a, b, c = st.columns(3)
        trailing = a.checkbox('Trailing Profit Lock', key='basket_bt_trailing')
        charges = b.checkbox('Deduct Est. Brokerage/Taxes Buffer', key='basket_bt_charges',
                             help='Target and trailing profit lock use net MTM. Max stop loss uses gross MTM.')
        expiry_only = c.checkbox('Expiry Days Only', key='basket_bt_expiry_only')
        trigger = floor = None
        if trailing:
            a, b = st.columns(2)
            trigger = a.number_input('Lock Trigger (₹)', min_value=0.01, value=300.0, step=50.0, key='basket_bt_trigger')
            floor = b.number_input('Lock Floor (₹)', min_value=0.0, value=100.0, step=50.0, key='basket_bt_floor')
        st.caption('Entry and exit require observed 1-minute closes for both legs at the same minute. '
                   'A missing quote for either fixed strike before exit marks the session unresolved.')
        st.caption('Legacy rolling candles use the exchange calendar when the contract expiry is absent.')
        if st.button('Run CE-PE Basket Backtest', type='primary', key='basket_bt_run',
                     disabled=ce is None or pe is None):
            st.session_state.pop('basket_bt_result', None)
            try:
                with st.spinner('Running the basket backtest…'):
                    result = basket.backtest_ce_pe_basket(
                        underlying, start, end, entry.strftime('%H:%M'), exit_at.strftime('%H:%M'), ce, pe, lots,
                        target, loss, trigger, floor, charges, expiry_only, lake_root=lake_root)
            except (ValueError, OSError, duckdb.Error) as exc:
                st.warning(str(exc))
            else:
                st.session_state['basket_bt_result'] = (result, f'{underlying} · {start} to {end}')
        if 'basket_bt_result' in st.session_state:
            _backtest_results(*st.session_state['basket_bt_result'])


def render_ce_pe_basket_page(lake_root=manual.LAKE):
    live, history = st.tabs(('Live / Paper Basket', 'Basket Backtest'), key='basket_tabs', on_change='rerun')
    if live.open:
        with live:
            _render_live(lake_root)
    if history.open:
        with history:
            _render_backtest(lake_root)
