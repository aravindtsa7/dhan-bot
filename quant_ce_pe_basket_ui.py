"""Streamlit tabs for CE + PE execution and historical simulation."""
from datetime import datetime, time, timedelta
from html import escape
import math
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

import quant_ce_pe_basket as basket
import quant_manual_options as manual
from quant_lake import rolling_moneyness
from quant_live_ui import option_quotes, rupees, ticket_intent, watcher
from quant_publication import PublicationBusyError
from quant_run_data import lake_cache_signature

CONFIRM_KEY = 'basket_confirm_live'
LIVE_TAB = 'Live / Paper Basket'
MONITOR_FRAGMENT = 'basket_monitor_poll'
MARK_FIELDS = ('leg_marks', 'net_mtm', 'gross_mtm', 'estimated_charges', 'checked_at')


def _reset_confirmation():
    st.session_state.pop(CONFIRM_KEY, None)


def _price(value):
    return '—' if value is None else rupees(value)


def _pnl_tone(value):
    return 'gain' if value is not None and value > 0 else 'loss' if value is not None and value < 0 else 'neutral'


def _pill(label, tone='neutral'):
    return f'<span class="basket-pill {tone}">{escape(str(label))}</span>'


def _label(value):
    return str(value).replace('_', ' ') if value else '—'


def _mode_pill(mode):
    return _pill(mode, 'live' if mode == 'LIVE' else 'paper')


def _status_pill(status):
    tone = ('gain' if status in ('ACTIVE', 'OPEN', 'CLOSED') else 'loss' if status in ('FAILED', 'REJECTED')
            else 'warn' if 'PENDING' in status else 'neutral')
    return _pill(_label(status), tone)


def _request_quotes():
    st.session_state['basket_refresh_quotes'] = True


def _render_header(index_quotes):
    tickers = []
    for name in ('NIFTY', 'SENSEX', 'BANKNIFTY'):
        _, sid = manual.UNDERLYINGS[name]
        price = index_quotes.get(('IDX_I', str(sid)))
        value = f'<strong>{price:,.2f}</strong>' if price is not None else '<strong aria-label="Quote unavailable">—</strong>'
        tickers.append(f'<div class="basket-ticker"><span>{name}</span>{value}</div>')
    st.html(f'<header class="basket-header"><h1>CE-PE Basket</h1>'
            f'<div class="basket-tickers" aria-label="Live index quotes">{"".join(tickers)}</div></header>')


def _legs(lake_root, underlying, expiry, strikes, last_spot):
    legs = {}
    with st.container(key='basket_leg_fields'):
        columns = st.columns(2, gap='small')
    for side, column in zip(basket.SIDES, columns):
        card = column.container(key=f'basket_leg_{side}')
        with card:
            st.html(f'<h3 class="basket-leg-title">{_pill(side, side.lower())} Leg</h3>')
            options = strikes[side]
            key = f'basket_strike_{side}_{underlying}_{expiry}'
            if options and st.session_state.get(key) not in options:
                st.session_state[key] = (min(options, key=lambda strike: abs(strike - last_spot))
                                         if last_spot else options[len(options) // 2])
            strike = st.selectbox(f'{side} Strike', options, key=key, disabled=not options,
                                  format_func=lambda price: f'{price:,.2f}'.rstrip('0').rstrip('.'))
            contract = manual.resolve_option_contract(underlying, expiry, strike, side, lake_root=lake_root) if strike else None
            order_col, price_col = st.columns(2, gap='small')
            kind = order_col.selectbox('Order Type', ('MARKET', 'LIMIT'), key=f'basket_type_{side}')
            limit = price_col.number_input('Limit Price', min_value=0.0, step=.05, format='%.2f',
                                    key=f'basket_limit_{side}', disabled=kind != 'LIMIT')
            legs[side] = dict(contract=contract, strike=strike, kind=kind, limit=limit, card=card)
    return legs


@st.fragment(run_every='3s')
def _render_builder(lake_root, root, *, has_live):
    refresh_quotes = st.session_state.pop('basket_refresh_quotes', False)
    keys = [('IDX_I', str(sid)) for _, sid in manual.UNDERLYINGS.values()]
    index_quotes = option_quotes(keys, refresh=refresh_quotes)

    header, refresh = st.columns([1.5, 1], vertical_alignment='center')
    header.html('<h2 class="basket-panel-title">2-Leg Basket Builder</h2>')
    with refresh.container(horizontal=True, horizontal_alignment='right'):
        st.button('Refresh quotes', key='basket_quote_refresh', on_click=_request_quotes)
    mode = st.radio('Execution Mode', ('PAPER', 'LIVE'), horizontal=True, key='basket_mode',
                    on_change=_reset_confirmation)
    confirmed = False
    if mode == 'LIVE' or has_live:
        confirmed = st.checkbox('Confirm Live Real-Money Orders', key=CONFIRM_KEY,
                                help='LIVE entry authorizes orders for both legs and automatic square-off under the rules below.')

    with st.container(key='basket_contract_fields'):
        underlying_col, expiry_col, lots_col, product_col = st.columns([1.05, 1.23, .76, 1], gap='small')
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
    legs = _legs(lake_root, underlying, expiry, strikes, index_quotes.get(spot_key))
    keys = [(leg['contract']['exchange_segment'], leg['contract']['security_id'])
            for leg in legs.values() if leg['contract']]
    quotes = option_quotes(keys, refresh=refresh_quotes)
    for leg in legs.values():
        contract = leg['contract']
        ltp = quotes.get((contract['exchange_segment'], contract['security_id'])) if contract else None
        details = f"Lot size {contract['lot_size']}" if contract else 'No contract'
        symbol = escape(contract['trading_symbol'], quote=True) if contract else ''
        leg['card'].html(f'<div class="basket-leg-quote"><span title="{symbol}">{details}</span>'
                         f'{_pill(f"LTP {_price(ltp)}", "live")}</div>')

    st.html(f'<div class="basket-risk-heading"><h3>Risk &amp; Auto-Exit Rules</h3>{_pill("EOD Auto-Exit", "live")}</div>')
    with st.container(key='basket_risk_fields'):
        target_col, loss_col, eod_col = st.columns(3, gap='small')
    target = target_col.number_input('Target Profit (₹)', min_value=0.01, value=500.0, step=50.0,
                                    key='basket_target')
    loss = loss_col.number_input('Max Stop Loss (₹)', min_value=0.0, value=500.0, step=50.0,
                                key='basket_loss', help='Zero disables the combined stop loss.')
    eod = eod_col.time_input('EOD Exit (IST)', value=time.fromisoformat(basket.EQUITY_EOD_EXIT_TIME),
                             step=60, key='basket_eod_exit')
    trail_col, buffer_col = st.columns(2)
    trailing = trail_col.toggle('Trailing Lock', key='basket_trailing')
    buffer = buffer_col.toggle('Charges Buffer', key='basket_charges',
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
        if issue := manual.live_entry_issue(root, [segment for segment, _ in keys], eod.strftime('%H:%M')):
            st.warning(issue)
    elif any(leg['kind'] == 'LIMIT' for leg in legs.values()):
        st.caption('PAPER enters both legs when both quotes are available and any limit is immediately fillable.')
    disabled = (any(not leg['contract'] or (leg['kind'] == 'LIMIT' and not leg['limit']) for leg in legs.values())
                or (mode == 'LIVE' and not confirmed))
    if st.button('Enter PE + CE Basket', type='primary', width='stretch',
                 key='basket_enter', disabled=disabled):
        try:
            opened = basket.enter_ce_pe_basket(
                underlying, expiry, legs['CE']['strike'], legs['PE']['strike'], lots, product,
                ce_order_type=legs['CE']['kind'], pe_order_type=legs['PE']['kind'],
                ce_limit_price=legs['CE']['limit'], pe_limit_price=legs['PE']['limit'],
                target_profit_inr=target, max_loss_inr=loss, trailing_lock_trigger_inr=trigger,
                trailing_lock_floor_inr=floor, include_charges_buffer=buffer, mode=mode,
                eod_exit_time=eod.strftime('%H:%M'),
                live_confirmed=confirmed, root=root, lake_root=lake_root, intent_id=ticket_intent('basket_entry_intent'))
            st.session_state.pop('basket_entry_intent', None)
            watcher(str(root))
        except (ValueError, OSError) as exc:
            st.warning(str(exc))
        else:
            st.session_state['basket_notice'] = f"{opened['underlying']} basket · {opened['status'].replace('_', ' ')}"
            st.session_state['basket_reset_confirmation'] = mode == 'LIVE'
            st.rerun()
    return confirmed


def _active(items):
    return [item for item in items if item['status'] not in basket.DONE]


def _mark_basis(item):
    return tuple((leg['quantity'], leg['entry_price'], leg.get('realized_pnl'), leg.get('external_closed_qty'))
                 for leg in (item['legs'][side] for side in basket.SIDES))


def _monitor_snapshot(root):
    snapshots = st.session_state.setdefault('basket_monitor_snapshots', {})
    key = str(Path(root).resolve())
    previous = snapshots.get(key, [])
    try:
        items = basket.load_baskets(root)
    except PublicationBusyError:
        return previous, 'Ledger busy · showing last snapshot'
    except (OSError, ValueError) as exc:
        return previous, f'Basket ledger unavailable · {exc}'

    saved = {item['id']: item for item in _active(previous)}
    for item in _active(items):
        last = saved.get(item['id'])
        if (item.get('net_mtm') is None and last and last.get('net_mtm') is not None
                and _mark_basis(item) == _mark_basis(last)):
            item.update({field: last.get(field) for field in MARK_FIELDS}, held_marks=True)
    snapshots[key] = items
    return items, None


def _exit_countdown(active):
    now = datetime.now(manual.IST)
    deadlines = []
    for item in active:
        opened = datetime.fromisoformat(item['opened_at']).date()
        cutoff = time.fromisoformat(item.get('eod_exit_time', basket.EQUITY_EOD_EXIT_TIME))
        deadlines.append(datetime.combine(opened, cutoff, tzinfo=manual.IST))
    if not deadlines:
        return '—'
    seconds = math.ceil((min(deadlines) - now).total_seconds())
    if seconds <= 0:
        return 'Exit due'
    hours, remaining = divmod(seconds, 3600)
    minutes, seconds = divmod(remaining, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}'


def _risk_progress(item):
    if not item or item.get('net_mtm') is None:
        return '—', 0, 'neutral', 'Combined target and max-loss progress'
    gross = item.get('gross_mtm')
    loss = item['max_loss_inr']
    if loss and gross is not None and gross < 0:
        label, level, tone = 'SL', -gross / loss, 'loss'
    else:
        label, level, tone = 'Target', max(0, item['net_mtm']) / item['target_profit_inr'], 'gain'
    return f'{label} {level:.0%}', min(100, round(level * 100)), tone, f"Most recent basket · {item['underlying']}"


def _render_kpis(active, *, refreshing, running, issue):
    values = [item.get('net_mtm') for item in active]
    net = sum(values) if values and all(value is not None for value in values) else None
    label, progress, tone, title = _risk_progress(active[-1] if active else None)
    if issue or any(item.get('held_marks') for item in active):
        refresh_state = _pill('Snapshot held', 'warn')
    elif active and not running:
        refresh_state = _pill('Watcher stopped', 'loss')
    elif any(item['status'] == 'ACTIVE' and item.get('net_mtm') is None for item in active):
        refresh_state = _pill('Waiting for quotes', 'warn')
    elif refreshing:
        refresh_state = _pill('Refresh · 2s', 'live')
    else:
        refresh_state = _pill('Refresh paused')
    st.html(f'''
        <div class="basket-kpis">
          <div class="basket-kpi"><span>Active Baskets</span><strong>{len(active):02}</strong></div>
          <div class="basket-kpi"><span>Live Net P&amp;L</span><strong class="{_pnl_tone(net)}">{_price(net)}</strong></div>
          <div class="basket-kpi" title="{escape(title, quote=True)}"><span>Target / SL</span><strong>{label}</strong>
            <div class="basket-progress" role="progressbar" aria-label="Target or stop-loss progress"
                 aria-valuenow="{progress}" aria-valuemin="0" aria-valuemax="100">
              <span class="{tone}" style="width:{progress}%"></span>
            </div>
          </div>
          <div class="basket-kpi"><span>Next EOD Exit</span><strong>{_exit_countdown(active)}</strong>{refresh_state}</div>
        </div>''')


def _leg_row(side, leg, mark):
    status = leg.get('reconciliation_status') or leg['status']
    return (f'<tr><th scope="row">{_pill(side, side.lower())}</th><td>{leg["strike"]:,.0f}</td>'
            f'<td>{leg["quantity"]:,}</td><td>{_price(leg["entry_price"])}</td><td>{_price(mark.get("ltp"))}</td>'
            f'<td class="{_pnl_tone(mark.get("pnl"))}">{_price(mark.get("pnl"))}</td>'
            f'<td>{_status_pill(status)}</td></tr>')


def _render_basket(item, root, confirmed):
    with st.container(key=f"basket_card_{item['id']}"):
        mtm = item.get('net_mtm')
        marks = item.get('leg_marks', {})
        rows = ''.join(_leg_row(side, item['legs'][side], marks.get(side, {})) for side in basket.SIDES)
        loss = f"−{_price(item['max_loss_inr'])}" if item['max_loss_inr'] else 'Off'
        trailing = (f"<span>Lock floor <b>{_price(item['trailing_lock_floor_inr'])}</b></span>"
                    if item['trailing_armed'] else '')
        charges = (f"<span>Est. charges <b>{_price(item['estimated_charges'])}</b></span>"
                   if item['include_charges_buffer'] and item.get('estimated_charges') is not None else '')
        checked = item.get('checked_at')
        stamp = datetime.fromisoformat(checked).strftime('%H:%M:%S') if checked else '—'
        quote_status = 'Last valid quote' if item.get('held_marks') else 'Quote batch'
        st.html(f'''
            <div class="basket-card-head">
              <div><h3>{escape(item['underlying'])}</h3><time>{escape(item['expiry'])}</time>
                {_mode_pill(item['mode'])}{_status_pill(item['status'])}</div>
              <div class="basket-card-pnl"><span>Net P&amp;L</span><strong class="{_pnl_tone(mtm)}">{_price(mtm)}</strong></div>
            </div>
            <div class="basket-card-rules"><span>Target <b>{_price(item['target_profit_inr'])}</b></span>
              <span>Max SL <b>{loss}</b></span><span>EOD <b>{escape(item['eod_exit_time'])} IST</b></span>{trailing}{charges}</div>
            <div class="basket-table-wrap"><table class="basket-table basket-leg-table" aria-label="Basket legs">
              <thead><tr><th>Leg</th><th>Strike</th><th>Qty</th><th>Entry</th><th>Live LTP</th><th>Leg P&amp;L</th><th>Status</th></tr></thead>
              <tbody>{rows}</tbody></table></div>''')
        quote, control = st.columns([1, 1], vertical_alignment='center', gap='small')
        quote.html(f'<div class="basket-card-note">{quote_status} <time>{stamp}</time>{" IST" if checked else ""}</div>')
        with control.container(horizontal=True, horizontal_alignment='right'):
            close = st.button('Square Off Basket', key=f"basket_close_{item['id']}",
                              disabled=item['mode'] == 'LIVE' and not confirmed)
        if close:
            try:
                result = basket.close_basket(item['id'], root=root, live_confirmed=confirmed)
            except (ValueError, OSError) as exc:
                st.session_state['basket_close_feedback'] = (item['id'], str(exc))
            else:
                st.session_state.pop('basket_close_feedback', None)
                st.session_state['basket_notice'] = f"{result['underlying']} · {_label(result['status'])}"
                st.session_state['basket_reset_confirmation'] = item['mode'] == 'LIVE'
                st.rerun()
        feedback = st.session_state.get('basket_close_feedback')
        if feedback and feedback[0] == item['id']:
            st.warning(feedback[1])
        if item.get('error'):
            st.warning(item['error'])
        if details := basket.broker_failure_text(item):
            st.warning(details)
        if item.get('exit_reason'):
            st.caption(f"Square-off reason · {_label(item['exit_reason'])}")


def _render_monitor_contents(root, confirmed, items, issue, *, refreshing):
    active = _active(items)
    running, watcher_issue = basket.basket_monitor_status(root)
    _render_kpis(active, refreshing=refreshing, running=running, issue=issue)
    blurb, control = st.columns([1, .50], vertical_alignment='center', gap='small')
    message = issue or watcher_issue or ('Live risk watcher running' if running else 'Live risk watcher stopped')
    blurb.html(f'<div class="basket-monitor-note" title="{escape(message, quote=True)}">{escape(message)}</div>')
    with control.container(horizontal=True, horizontal_alignment='right'):
        check = st.button('Check now', key='basket_check', disabled=not active,
                          help='Refresh prices and evaluate target, stop loss and square-off rules.')
    if check:
        try:
            basket.evaluate_and_manage_baskets(root)
        except (OSError, ValueError) as exc:
            st.warning(str(exc))
        else:
            st.rerun()
    with st.container(key='basket_monitor_cards'):
        for item in active:
            _render_basket(item, root, confirmed)
        if not active:
            label = 'Basket snapshot unavailable' if issue else 'No active baskets'
            detail = 'Waiting for the ledger to respond.' if issue else 'Open a PE + CE basket to monitor its positions and exit levels.'
            st.html(f'<div class="basket-empty"><strong>{label}</strong><span>{detail}</span></div>')


def _stop_monitor_ticks():
    # Streamlit 1.66 has no public way for a fragment to stop its own timer.
    # Cancel the browser interval without rerunning the builder or history.
    from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
    from streamlit.runtime.scriptrunner import get_script_run_ctx

    ctx = get_script_run_ctx()
    if ctx:
        message = ForwardMsg()
        message.stop_auto_rerun.fragment_ids.extend(ctx.fragment_storage.resolve_target(MONITOR_FRAGMENT))
        ctx.enqueue(message)


@st.fragment(run_every='2s', key=MONITOR_FRAGMENT)
def _render_monitor(root, confirmed, auto_refresh=True):
    if confirmed is None:
        confirmed = st.session_state.get(CONFIRM_KEY, False)
    items, issue = _monitor_snapshot(root)
    refreshing = auto_refresh or bool(_active(items)) or issue is not None
    if not refreshing:
        _stop_monitor_ticks()
    _render_monitor_contents(root, confirmed, items, issue, refreshing=refreshing)


def _render_history(items):
    with st.container(key='basket_history'):
        heading, refresh = st.columns([4, 1], vertical_alignment='center', gap='small')
        heading.html('<h2 class="basket-panel-title">Closed Baskets History</h2>')
        with refresh.container(horizontal=True, horizontal_alignment='right'):
            st.button('Refresh history', key='basket_history_refresh')
        rows = []
        for item in reversed(items):
            if item['status'] not in basket.DONE:
                continue
            net = item.get('realized_pnl')
            exit_reason = item.get('exit_reason')
            reason_tone = {'TARGET_PROFIT_HIT': 'gain', 'TRAILING_LOCK_HIT': 'gain', 'MAX_LOSS_HIT': 'loss',
                           'ENTRY_INCOMPLETE': 'warn', 'EXTERNAL_POSITION_DRIFT': 'warn', 'EOD_EXIT': 'live'}.get(exit_reason, 'neutral')
            legs = ''.join(f'<td><small>{leg["strike"]:,.0f}</small> {_price(leg["entry_price"])} → '
                           f'{_price(leg["exit_price"])}</td>' for leg in (item['legs'][side] for side in basket.SIDES))
            closed = datetime.fromisoformat(item['closed_at']).strftime('%d %b %Y %H:%M:%S')
            errors = basket.broker_failure_text(item)
            rows.append(f'<tr><td>{closed}</td><th scope="row">{escape(item["underlying"])}</th>'
                        f'<td>{_mode_pill(item["mode"])}</td><td>{_status_pill(item["status"])}</td>{legs}'
                        f'<td>{_pill(_label(exit_reason), reason_tone)}</td>'
                        f'<td class="{_pnl_tone(net)}">{_price(net)}</td><td>{escape(errors) or "—"}</td></tr>')
        if rows:
            st.html('<div class="basket-table-wrap"><table class="basket-table basket-history-table" aria-label="Closed Baskets History">'
                    '<thead><tr><th>Closed (IST)</th><th>Underlying</th><th>Mode</th><th>Status</th><th>PE Entry → Exit</th>'
                    '<th>CE Entry → Exit</th><th>Exit Reason</th><th>Net P&amp;L</th><th>Dhan errors</th></tr></thead>'
                    f'<tbody>{"".join(rows)}</tbody></table></div>')
        else:
            st.html('<div class="basket-history-empty">No completed baskets yet.</div>')


def _render_live(lake_root, root):
    if st.session_state.pop('basket_reset_confirmation', False):
        _reset_confirmation()
    if notice := st.session_state.pop('basket_notice', None):
        st.info(notice)
    items, issue = _monitor_snapshot(root)
    active = _active(items)
    with st.container(key='basket_terminal'):
        builder, monitor = st.columns([.44, .56], gap='medium')
    with builder.container(key='basket_builder'):
        try:
            _render_builder(lake_root, root, has_live=any(item['mode'] == 'LIVE' for item in active))
        except (ValueError, OSError) as exc:
            st.warning(f'Basket builder unavailable · {exc}')
    with monitor.container(key='basket_monitor'):
        heading, controls = st.columns([1.35, 1], vertical_alignment='center', gap='small')
        heading.html('<h2 class="basket-panel-title">Live Basket Monitor</h2>')
        with controls.container(horizontal=True, horizontal_alignment='right'):
            auto_refresh = st.toggle('Auto-refresh', value=True, key='basket_auto_refresh',
                                     help='Active baskets refresh every 2 seconds. This also refreshes the monitor while idle.')
        if auto_refresh or active:
            _render_monitor(root, None, auto_refresh)
        else:
            _render_monitor_contents(root, st.session_state.get(CONFIRM_KEY, False), items, issue, refreshing=False)
    _render_history(items)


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
        with st.expander('Skipped Sessions', key='basket_bt_skipped', on_change='rerun'):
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
        ce_choices = sorted(offsets['CE'], key=lambda offset: (abs(offset), -offset))
        pe_choices = sorted(offsets['PE'], key=lambda offset: (abs(offset), offset))
        a, b, c = st.columns(3)
        ce = a.selectbox('CE Offset', ce_choices, key=f'basket_bt_ce_{underlying}', format_func=rolling_moneyness)
        pe = b.selectbox('PE Offset', pe_choices, key=f'basket_bt_pe_{underlying}', format_func=rolling_moneyness)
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


@st.fragment(run_every='3s')
def _basket_tickers(live_selected):
    keys = [('IDX_I', str(sid)) for _, sid in manual.UNDERLYINGS.values()]
    _render_header(option_quotes(keys) if live_selected else {})


def render_ce_pe_basket_page(lake_root=manual.LAKE, *, trading_root=None):
    root = Path(trading_root) if trading_root is not None else Path(lake_root) / 'paper_trades'
    # Keep the monitor preference and expander state when their tab is hidden.
    live_selected = st.session_state.get('basket_tabs', LIVE_TAB) == LIVE_TAB
    hidden_widget = 'basket_bt_skipped' if live_selected else 'basket_auto_refresh'
    if hidden_widget in st.session_state:
        st.session_state[hidden_widget] = st.session_state[hidden_widget]
    with st.container(key='basket_workspace'):
        _basket_tickers(live_selected)
        live, history = st.tabs((LIVE_TAB, 'Basket Backtest'), key='basket_tabs', on_change='rerun')
        if live.open:
            with live:
                _render_live(lake_root, root)
        if history.open:
            with history:
                _render_backtest(lake_root)
