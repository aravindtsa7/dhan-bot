"""Streamlit resources for broker display data and the square-off watcher."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape
import os
from threading import Lock
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests
import streamlit as st

from quant_dhan_auth import credentials, token_expiry
from quant_dhan_http import public_ipv4, request
from quant_workspace import watcher_enabled

INDEX_KEYS = (('IDX_I', '13'), ('IDX_I', '51'), ('IDX_I', '25'))
INDEX_LABELS = ('NIFTY', 'SENSEX', 'BANKNIFTY')


def ticket_intent(key):
    return st.session_state.setdefault(key, uuid4().hex)


def rupees(value):
    return 'N/A' if value is None else f'₹{value:,.2f}'


def option_quotes(keys, *, refresh=False):
    keys = tuple(keys)
    prices = market_quotes(keys, refresh=refresh)
    return {key: prices.get(key) for key in keys}


class BackgroundReads:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='terminal-read')
        self.lock = Lock()
        self.entries = {}

    def poll(self, key, read, *, ttl, fallback=None, refresh=False):
        now = time.monotonic()
        with self.lock:
            for old, (_, last, task) in tuple(self.entries.items()):
                if old != key and (task is None or task.done()) and now - last > 300:
                    self.entries.pop(old)
            value, completed, pending = self.entries.get(key, (fallback, float('-inf'), None))
            if pending is not None and pending.done():
                try:
                    value = pending.result()
                except (OSError, ValueError, requests.RequestException):
                    value = fallback
                completed, pending = now, None
            if pending is None and (refresh or now - completed >= ttl):
                if sum(task is not None and not task.done() for _, _, task in self.entries.values()) < 16:
                    pending = self.pool.submit(read)
                    if value is fallback:
                        completed = now
            self.entries[key] = value, completed, pending
            return value


@st.cache_resource(show_spinner=False)
def background_reads():
    return BackgroundReads()


@st.cache_resource(show_spinner=False)
def watcher(root):
    from quant_ce_pe_basket import start_basket_monitor
    return start_basket_monitor(root) if watcher_enabled(root) else None


@st.cache_data(ttl=3, show_spinner=False, max_entries=256)
def _quotes_cached(keys, account, fresh_only, revision):
    if any(segment == 'MCX_COMM' for segment, _ in keys):
        from quant_mcx_options import fetch_mcx_market_ltps
        return fetch_mcx_market_ltps(keys, fresh_only=fresh_only)
    from quant_manual_options import fetch_market_ltps
    return fetch_market_ltps(keys, fresh_only=True) if fresh_only else fetch_market_ltps(keys)


def market_quotes(keys, *, fresh_only=False, refresh=False):
    keys = tuple(sorted(set(keys)))
    if not keys:
        return {}
    account = credentials()
    if not all(account) or os.getenv('QUANT_UI_OFFLINE') == '1':
        return {}
    key = ('quotes', keys, account, fresh_only)
    revision = time.monotonic_ns() if refresh else None
    return background_reads().poll(key, lambda: _quotes_cached(keys, account, fresh_only, revision),
                                   ttl=3, fallback={}, refresh=refresh)


@st.cache_data(ttl=3, show_spinner=False, max_entries=8)
def _fund_status(account):
    client, token = account
    from quant_manual_options import _auth_rejected, _refresh_token
    try:
        response = request('GET', 'https://api.dhan.co/v2/fundlimit', timeout=3,
                           headers={'client-id': client, 'access-token': token})
        body = response.json()
    except (ValueError, requests.RequestException):
        return 'Unverified'
    if _auth_rejected(response.status_code, body):
        _refresh_token(client, token)
        return 'Rejected'
    if (response.status_code == 200 and isinstance(body, dict) and
            ('availabelBalance' in body or 'availableBalance' in body)):
        return 'Verified'
    return 'Unverified'


@st.cache_data(ttl=300, show_spinner=False)
def _outbound_ipv4():
    return public_ipv4()


def status_pill(label, tone):
    return f'<span class="terminal-status terminal-status-{tone}">{escape(label)}</span>'


@st.fragment(run_every='3s')
def readiness(root):
    from quant_ce_pe_basket import basket_monitor_heartbeat, live_risk_issue
    from quant_manual_options import watcher_issue

    account = credentials()
    offline = os.getenv('QUANT_UI_OFFLINE') == '1'
    expiry = token_expiry(account[1])
    if offline:
        token = 'Offline'
        ip = 'Offline'
    else:
        reads = background_reads()
        ip = reads.poll(('public-ipv4',), _outbound_ipv4, ttl=300, fallback='Unavailable')
        if not all(account):
            token = 'Missing'
        else:
            token = reads.poll(('funds', account), lambda: _fund_status(account), ttl=3, fallback='Checking')
        if expiry is not None and expiry <= time.time() and token != 'Verified':
            token = 'Expired'
    heartbeat = basket_monitor_heartbeat(root)
    watcher_error = watcher_issue(root, time.time())
    risk_error = live_risk_issue(root, account[0]) if account[0] else watcher_error
    pulse = datetime.fromtimestamp(heartbeat, ZoneInfo('Asia/Kolkata')).strftime('%H:%M:%S IST') if heartbeat else 'Waiting'
    connection = status_pill('CONNECTED', 'connected') if token == 'Verified' and not risk_error else status_pill('DEGRADED', 'degraded')
    risk_note = f'<p>{escape(risk_error)}</p>' if risk_error else ''
    st.html(f'<section class="terminal-health"><header>Live readiness {connection}</header>'
            f'<dl><dt>Outbound IPv4</dt><dd>{escape(ip)}</dd><dt>Dhan token</dt><dd>{escape(token)}</dd>'
            f'<dt>Watcher heartbeat</dt><dd>{escape(pulse)}</dd></dl>{risk_note}</section>')


@st.fragment(run_every='3s')
def index_tickers():
    prices = market_quotes(INDEX_KEYS)
    rows = []
    for key, name in zip(INDEX_KEYS, INDEX_LABELS):
        price = prices.get(key)
        text = f'{price:,.2f}' if price is not None else '—'
        rows.append(f'<span class="ticker"><b>{name}</b> {text}</span>')
    st.html(f'<div class="ticker-bar" aria-label="Dhan index quotes">{"".join(rows)}</div>')
