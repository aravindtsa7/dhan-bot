"""MCX manual and basket tickets for the terminal."""
from datetime import time
from pathlib import Path

import pandas as pd
import streamlit as st

from quant_live_ui import market_quotes, rupees, status_pill, ticket_intent, watcher

import quant_ce_pe_basket as baskets
import quant_manual_options as manual
import quant_mcx_options as mcx
from quant_publication import PublicationBusyError


def _confirmation(prefix, has_live):
    key = f'{prefix}_confirmed'
    if st.session_state.pop(f'{prefix}_reset', False):
        st.session_state.pop(key, None)
    if notice := st.session_state.pop(f'{prefix}_notice', None):
        st.info(notice)
    mode = st.radio('Execution Mode', ('PAPER', 'LIVE'), horizontal=True, key=f'{prefix}_mode',
                    format_func={'PAPER': 'PAPER (Virtual)', 'LIVE': 'LIVE (Real Dhan Order)'}.get,
                    on_change=lambda: st.session_state.pop(key, None))
    st.html(status_pill(mode, mode.lower()))
    confirmed = False
    if mode == 'LIVE' or has_live:
        confirmed = st.checkbox('Confirm Live Real-Money Orders', key=key,
                                help='LIVE intraday entry authorizes EOD square-off at 23:15 IST and enabled exit rules.')
    return mode, confirmed


def _action(callback, prefix, root, *, live=False, start=False, entry=False):
    try:
        result = callback()
        if entry:
            st.session_state.pop(f'{prefix}_intent', None)
        if start:
            watcher(str(root))
    except (ValueError, OSError) as exc:
        st.warning(str(exc))
        return
    if isinstance(result, list):
        notice = ' · '.join(f"{row['trading_symbol']} {row.get('error') or manual.position_failure_text(row) or row['status']}"
                            for row in result)
    else:
        notice = f"{result.get('trading_symbol', result.get('underlying', 'MCX'))} · {result['status'].replace('_', ' ')}"
        failure = baskets.broker_failure_text(result) if 'legs' in result else manual.position_failure_text(result)
        if failure:
            notice += ' · ' + failure
    st.session_state[f'{prefix}_notice'] = notice
    st.session_state[f'{prefix}_reset'] = live
    st.rerun()


def _contract_selection(lake_root, prefix):
    a, b, c = st.columns(3)
    names = mcx.list_mcx_underlyings(lake_root=lake_root)
    name = a.selectbox('Commodity Underlying', names, key=f'{prefix}_underlying', disabled=not names)
    expiries = mcx.list_mcx_expiries(name, lake_root=lake_root) if name else []
    expiry = b.selectbox('Expiry', expiries, key=f'{prefix}_expiry_{name}', disabled=not expiries)
    lots = c.number_input('Lots', min_value=1, value=1, step=1, key=f'{prefix}_lots')
    if not expiry:
        st.info('No upcoming MCX commodity options in the local Dhan scrip master.')
    return name, expiry, lots


def _leg(lake_root, prefix, name, expiry, side):
    strikes = mcx.list_mcx_strikes(name, expiry, side, lake_root=lake_root) if expiry else []
    strike = st.selectbox(f'{side} Strike Price', strikes, index=len(strikes) // 2 if strikes else None,
                          key=f'{prefix}_{name}_{expiry}_{side}', disabled=not strikes, format_func=lambda k: f'{k:g}')
    return mcx.resolve_mcx_option_contract(name, expiry, strike, side, lake_root=lake_root) if strike else None


def _leg_badge(contract, quotes):
    if not contract:
        return
    ltp = quotes.get((mcx.SEGMENT, contract['security_id']))
    st.badge(f"{contract['trading_symbol']} · Live LTP {rupees(ltp)}", color='blue')
    if contract['pnl_multiplier']:
        st.caption(f"Security ID {contract['security_id']} · ₹{contract['pnl_multiplier']:g} per point per contract")
    else:
        st.warning('Trading requires a verified premium multiplier for this commodity.')


@st.fragment(run_every='3s')
def _manual_builder(lake_root, root, mode, confirmed):
    name, expiry, lots = _contract_selection(lake_root, 'mcx_manual')
    side_col, strike_col = st.columns([1, 2])
    side = side_col.selectbox('Option Type', ('CE', 'PE'), key='mcx_manual_side')
    with strike_col:
        contract = _leg(lake_root, 'mcx_manual', name, expiry, side)
    refresh = st.button('Refresh LTP', key='mcx_manual_refresh', disabled=contract is None)
    key = (mcx.SEGMENT, contract['security_id']) if contract else None
    quotes = market_quotes([key], refresh=refresh) if key else {}
    _leg_badge(contract, quotes)
    a, b, c = st.columns(3)
    order = a.selectbox('Order Type', ('MARKET', 'LIMIT'), key='mcx_manual_order')
    price = b.number_input('Limit Price', min_value=0.0, step=.05, disabled=order != 'LIMIT', key='mcx_manual_limit')
    product = c.selectbox('Product', ('INTRADAY', 'MARGIN'), key='mcx_manual_product')
    a, b, c, d = st.columns(4)
    unit = a.selectbox('Target / SL Unit', ('INR', 'POINTS'), key='mcx_manual_unit',
                       format_func={'INR': 'INR (₹ Profit/Loss)', 'POINTS': 'Points'}.get)
    inr = unit == 'INR'
    step = 10.0 if inr else .05
    target = b.number_input('Target Profit', min_value=0.0, value=250.0 if inr else 5.0, step=step,
                            key=f'mcx_manual_target_{unit}', help='Zero disables the target.')
    stop = c.number_input('Stop Loss', min_value=0.0, value=300.0 if inr else 5.0, step=step,
                            key=f'mcx_manual_stop_{unit}', help='Zero disables the stop.')
    trigger = d.number_input('Breakeven Trigger', min_value=0.0, step=step, key=f'mcx_manual_trigger_{unit}',
                              help='Zero disables the breakeven trigger.')
    a, b = st.columns(2)
    auto = a.checkbox('Auto-Square-Off on Target/SL', value=True, key='mcx_manual_auto')
    charges = b.checkbox('Deduct Est. Charges Buffer', key='mcx_manual_charges', disabled=not inr,
                         help='The INR target uses P&L after estimated charges. Stop loss and breakeven use price movement.')
    ltp = quotes.get(key)
    disabled = (not contract or not contract['pnl_multiplier'] or (mode == 'LIVE' and not confirmed)
                or (order == 'LIMIT' and not price) or (mode == 'PAPER' and not ltp))
    if st.button(f'BUY {side}', type='primary', key='mcx_manual_buy', disabled=disabled):
        _action(lambda: mcx.place_mcx_manual_order(
            contract, lots, mode=mode, order_type=order, limit_price=price, product=product, ltp=ltp,
            target_profit=target, stop_loss=stop, sl_tp_unit=unit, trailing_breakeven_trigger=trigger,
            include_charges_buffer=charges, auto_exit_enabled=auto, live_confirmed=confirmed, root=root,
            intent_id=ticket_intent('mcx_manual_intent')),
            'mcx_manual', root, live=mode == 'LIVE', start=True, entry=True)


def _monitor_quotes(positions, items):
    keys = mcx.mcx_open_quote_keys(positions, items)
    fresh_only = any(item['mode'] == 'LIVE' and item['status'] == 'ACTIVE' for item in items)
    return market_quotes(keys, fresh_only=fresh_only)


@st.fragment(run_every='1s')
def _manual_monitor(root, confirmed):
    try:
        quotes = _monitor_quotes(mcx.load_mcx_manual_positions(root), mcx.load_mcx_baskets(root))
        positions = [p for p in mcx.load_mcx_manual_positions(root, quotes=quotes)
                     if p['status'] in ('OPEN', 'ENTRY PENDING', 'EXIT PENDING')]
        orders = mcx.load_mcx_manual_orders(root)
    except PublicationBusyError:
        return
    except (OSError, ValueError) as exc:
        st.warning(f'MCX positions unavailable · {exc}')
        return
    st.subheader('Open MCX Positions')
    if not positions:
        st.info('No open MCX positions.')
    if any(p['status'] != 'OPEN' for p in positions):
        if st.button('Refresh LIVE order status', key='mcx_manual_sync'):
            try:
                manual.refresh_manual_orders(root, ledger=mcx.MCX_LEDGER)
            except PublicationBusyError:
                return
            except (OSError, ValueError) as exc:
                st.warning(str(exc))
            else:
                st.rerun()
    for p in positions:
        key = mcx.SEGMENT, p['security_id']
        ltp = p['current_ltp']
        position_id = p['id']
        live = p['mode'] == 'LIVE'
        with st.container(border=True):
            title, mark, pnl, watch, action = st.columns([2.4, 1.2, 1.3, 1.25, .65], vertical_alignment='center')
            title.markdown(f"**{p['trading_symbol']}**")
            title.caption(f"{p['mode']} · BUY · {p['quantity']} contracts · Entry {rupees(p['entry_price'])}")
            mark.metric('Live LTP', rupees(ltp),
                        help='Last available quote.' if ltp is not None and key not in quotes else None)
            pnl.metric('Unrealized P&L', rupees(p['unrealized_pnl']))
            can_exit = manual._can_exit(p)
            status = p['status'] if p['status'] != 'OPEN' else 'Off'
            if p.get('pending_entry_exit'):
                status = 'Waiting for entry cancellation'
            elif can_exit and p['auto_exit_enabled']:
                status = p.get('auto_exit_reason') or ('Breakeven armed' if p.get('trailing_breakeven_armed')
                                                      else 'Watching' if p['current_ltp'] else 'Waiting for LTP')
            watch.caption('Auto-Watch Status')
            watch.write(status)
            if action.button('Exit', key=f'mcx_exit_{position_id}',
                             disabled=not can_exit or (live and not confirmed)):
                _action(lambda: mcx.exit_mcx_manual_position(position_id, ltp=quotes.get(key),
                                                             live_confirmed=confirmed, root=root),
                        'mcx_manual', root, live=live)
            if error := manual.manual_watch_error(position_id, root):
                st.warning(error)
            if failure := manual.position_failure_text(p):
                st.warning(failure)
            if can_exit and not (p.get('auto_exit_reason') or p.get('pending_entry_exit')):
                unit = '₹' if p['sl_tp_unit'] == 'INR' else 'pts'
                step = 10.0 if p['sl_tp_unit'] == 'INR' else .05
                with st.form(f'mcx_rules_{position_id}', border=False):
                    a, b, c = st.columns(3, vertical_alignment='bottom')
                    target = a.number_input(f'Target ({unit})', min_value=0.0, value=p['target_profit'] or 0.0,
                                            step=step, key=f'mcx_edit_target_{position_id}')
                    stop = b.number_input(f'Stop Loss ({unit})', min_value=0.0, value=p.get('stop_loss') or 0.0,
                                          step=step, key=f'mcx_edit_stop_{position_id}')
                    save = c.form_submit_button('Update Target / SL')
                if save:
                    _action(lambda: mcx.update_mcx_manual_targets(position_id, target_profit=target, stop_loss=stop, root=root),
                            'mcx_manual', root)
    opened = [p for p in positions if manual._can_exit(p)]
    live = any(p['mode'] == 'LIVE' for p in opened)
    if st.button('Exit All MCX Positions', key='mcx_exit_all', disabled=not opened or (live and not confirmed)):
        _action(lambda: mcx.exit_all_mcx_manual_positions(root=root, quotes=quotes, live_confirmed=confirmed),
                'mcx_manual', root, live=live)
    with st.expander('Recent MCX order history'):
        for row in orders:
            row['broker_details'] = manual.order_event_failure_text(row)
        _history(orders, {'timestamp': 'Time (IST)', 'symbol': 'Symbol', 'mode': 'Mode', 'side': 'Side',
                          'status': 'Status', 'filled_qty': 'Contracts', 'fill_price': 'Fill Price',
                          'exit_reason': 'Exit Reason', 'broker_details': 'Dhan error'})


def _history(rows, columns):
    if rows:
        st.dataframe(pd.DataFrame(rows)[list(columns)].rename(columns=columns), hide_index=True, width='stretch')
    else:
        st.info('No completed exits yet.')


@st.fragment(run_every='3s')
def _basket_builder(lake_root, root, mode, confirmed):
    name, expiry, lots = _contract_selection(lake_root, 'mcx_basket')
    leg_columns = st.columns(2)
    legs = {}
    for side, column in zip(baskets.SIDES, leg_columns):
        with column:
            legs[side] = _leg(lake_root, 'mcx_basket', name, expiry, side)
    refresh = st.button('Refresh Leg LTP', key='mcx_basket_refresh', disabled=not expiry)
    keys = [(mcx.SEGMENT, leg['security_id']) for leg in legs.values() if leg]
    quotes = market_quotes(keys, refresh=refresh)
    for side, column in zip(baskets.SIDES, leg_columns):
        with column:
            _leg_badge(legs[side], quotes)
    a, b, c = st.columns(3)
    target = a.number_input('Target Profit (₹)', min_value=.01, value=500.0, step=50.0, key='mcx_basket_target')
    loss = b.number_input('Max Stop Loss (₹)', min_value=0.0, value=500.0, step=50.0, key='mcx_basket_stop')
    product = c.selectbox('Product', ('INTRADAY', 'MARGIN'), key='mcx_basket_product')
    a, b, c = st.columns(3)
    trailing = a.checkbox('Trailing Profit Lock', key='mcx_basket_trailing')
    charges = b.checkbox('Deduct Est. Charges Buffer', key='mcx_basket_charges',
                         help='Target and trailing profit lock use net MTM. Max stop loss uses gross MTM.')
    eod = c.time_input('EOD Exit (IST)', value=time.fromisoformat(baskets.MCX_EOD_EXIT_TIME),
                       step=60, key='mcx_basket_eod_exit')
    trigger = floor = None
    if trailing:
        a, b = st.columns(2)
        trigger = a.number_input('Lock Trigger (₹)', min_value=.01, value=300.0, step=50.0, key='mcx_basket_trigger')
        floor = b.number_input('Lock Floor (₹)', min_value=0.0, value=100.0, step=50.0, key='mcx_basket_floor')
    disabled = (any(not leg or not leg['pnl_multiplier'] for leg in legs.values())
                or (mode == 'LIVE' and not confirmed)
                or (mode == 'PAPER' and any(key not in quotes for key in keys)))
    if mode == 'LIVE':
        st.caption('Dhan fills each LIVE leg independently. An incomplete entry is reconciled and unwound.')
    if st.button('Enter MCX PE + CE Basket', type='primary', key='mcx_basket_enter', disabled=disabled):
        _action(lambda: mcx.enter_mcx_ce_pe_basket(
            name, expiry, legs['CE']['strike'], legs['PE']['strike'], lots, product_type=product,
            target_profit_inr=target, max_loss_inr=loss, trailing_lock_trigger_inr=trigger,
            trailing_lock_floor_inr=floor, include_charges_buffer=charges, mode=mode,
            eod_exit_time=eod.strftime('%H:%M'),
            live_confirmed=confirmed, root=root, lake_root=lake_root, intent_id=ticket_intent('mcx_basket_intent'),
            quotes=quotes if mode == 'PAPER' else None),
            'mcx_basket', root, live=mode == 'LIVE', start=True, entry=True)


@st.fragment(run_every='1s')
def _basket_monitor(root, confirmed):
    try:
        quotes = _monitor_quotes(mcx.load_mcx_manual_positions(root), mcx.load_mcx_baskets(root))
        items = mcx.load_mcx_baskets(root, quotes=quotes)
    except PublicationBusyError:
        return
    except (OSError, ValueError) as exc:
        st.warning(f'MCX baskets unavailable · {exc}')
        return
    st.subheader('Active MCX Baskets')
    active = [item for item in items if item['status'] not in baskets.DONE]
    if not active:
        st.info('No active MCX baskets.')
    for item in active:
        with st.container(border=True):
            st.markdown(f"**{item['underlying']} · {item['expiry']} · {item['mode']}**")
            st.caption('ACTIVE / WATCHING' if item['status'] == 'ACTIVE' else item['status'].replace('_', ' '))
            st.caption(f"EOD square-off at {item['eod_exit_time']} IST")
            marks = item.get('leg_marks', {})
            a, b, c = st.columns(3)
            for side, column in zip(baskets.SIDES, (a, b)):
                leg = item['legs'][side]
                mark = marks.get(side, {})
                ltp = mark.get('ltp')
                key = mcx.SEGMENT, leg['security_id']
                column.metric(f'{side} Entry vs LTP', f"{rupees(leg['entry_price'])} → {rupees(ltp)}",
                              delta=rupees(mark['pnl']) if mark.get('pnl') is not None else None,
                              help='Last available quote.' if ltp is not None and key not in quotes else None)
                column.caption(f"{leg['trading_symbol']} · Open qty {leg['quantity']} · {leg['status']}")
            mtm, target = item.get('net_mtm'), item['target_profit_inr']
            c.metric('Combined Net MTM', rupees(mtm))
            if item['include_charges_buffer'] and item.get('gross_mtm') is not None:
                c.caption(f"Gross MTM for max loss {rupees(item['gross_mtm'])}")
            st.progress(max(0.0, min(1.0, (mtm or 0) / target)),
                        text=f"Target {rupees(target)} · Max loss {rupees(item['max_loss_inr'])}")
            if item.get('error'):
                st.warning(item['error'])
            live = item['mode'] == 'LIVE'
            if st.button('Square Off Both Legs Now', key=f"mcx_close_{item['id']}", disabled=live and not confirmed):
                _action(lambda: mcx.close_mcx_basket(item['id'], root=root, live_confirmed=confirmed),
                        'mcx_basket', root, live=live)
    st.markdown('#### Closed MCX Baskets')
    history = [dict(item, **{f'{side} {key}': item['legs'][side][f'{key}_price']
                            for side in baskets.SIDES for key in ('entry', 'exit')})
               for item in reversed(items) if item['status'] in baskets.DONE]
    _history(history, {'closed_at': 'Closed at (IST)', 'underlying': 'Commodity', 'mode': 'Mode',
                       'PE entry': 'PE Entry', 'PE exit': 'PE Exit', 'CE entry': 'CE Entry', 'CE exit': 'CE Exit',
                       'exit_reason': 'Exit Reason', 'realized_pnl': 'Realized P&L (₹)'})


def render_mcx_options_page(lake_root=manual.LAKE, *, trading_root=None):
    root = Path(trading_root) if trading_root is not None else Path(lake_root) / 'paper_trades'
    single, pair = st.tabs(('MCX Manual (Single CE / PE)', 'MCX CE-PE Basket'), key='mcx_option_tabs', on_change='rerun')
    if single.open:
        with single, st.container(border=True, key='mcx_manual_options'):
            try:
                has_live = any(p['mode'] == 'LIVE' and p['status'] in ('OPEN', 'ENTRY PENDING', 'EXIT PENDING')
                               for p in mcx.load_mcx_manual_positions(root))
                mode, confirmed = _confirmation('mcx_manual', has_live)
                _manual_builder(lake_root, root, mode, confirmed)
                _manual_monitor(root, confirmed)
            except (OSError, ValueError) as exc:
                st.warning(f'MCX manual options unavailable · {exc}')
    if pair.open:
        with pair, st.container(border=True, key='mcx_basket_options'):
            try:
                has_live = any(p['mode'] == 'LIVE' and p['status'] not in baskets.DONE for p in mcx.load_mcx_baskets(root))
                mode, confirmed = _confirmation('mcx_basket', has_live)
                _basket_builder(lake_root, root, mode, confirmed)
                _basket_monitor(root, confirmed)
            except (OSError, ValueError) as exc:
                st.warning(f'MCX baskets unavailable · {exc}')
