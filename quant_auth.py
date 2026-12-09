"""Session authentication for the Streamlit terminal."""
import hmac
import json
from math import ceil
import os
from pathlib import Path
import secrets
from time import monotonic

from dotenv import dotenv_values
import streamlit as st


ENV_FILE = Path(__file__).resolve().with_name('.env')
MAX_ATTEMPTS = 5
COOLDOWN_SECONDS = 30
_SESSION_KEY = secrets.token_bytes(32)
_SESSION = '_terminal_auth_session'
_ATTEMPTS = '_terminal_auth_attempts'
_LOCKED_UNTIL = '_terminal_auth_locked_until'
_USERNAME = '_terminal_auth_username'
_PASSWORD = '_terminal_auth_password'


def _configuration():
    try:
        values = dotenv_values(ENV_FILE, interpolate=False, encoding='utf-8-sig')
    except (OSError, UnicodeError):
        return True, None

    def setting(name):
        return os.environ.get(name, values.get(name) or '')

    required = setting('DHAN_UI_AUTH_REQUIRED').strip()
    enabled = setting('DHAN_UI_AUTH_ENABLED').strip()
    if required not in ('', '0', '1') or enabled not in ('', '0', '1'):
        return True, None
    username = setting('DHAN_UI_USERNAME')
    password = setting('DHAN_UI_PASSWORD')
    gated = required == '1' or enabled == '1' or (not enabled and bool(username or password))
    credentials = (username, password) if username.strip() and password.strip() else None
    return gated, credentials


def _session_proof(credentials):
    return hmac.digest(_SESSION_KEY, json.dumps(credentials).encode(), 'sha256')


def _submit():
    state = st.session_state
    username = state.pop(_USERNAME, '')
    password = state.pop(_PASSWORD, '')
    now = monotonic()
    deadline = state.get(_LOCKED_UNTIL)
    if deadline is not None:
        if now < deadline:
            return
        state.pop(_LOCKED_UNTIL, None)
        state.pop(_ATTEMPTS, None)

    gated, credentials = _configuration()
    if not gated or credentials is None:
        return
    user_matches = hmac.compare_digest(username.encode(), credentials[0].encode())
    password_matches = hmac.compare_digest(password.encode(), credentials[1].encode())
    if user_matches and password_matches:
        state[_SESSION] = _session_proof(credentials)
        state.pop(_ATTEMPTS, None)
        return
    state[_ATTEMPTS] = state.get(_ATTEMPTS, 0) + 1
    if state[_ATTEMPTS] >= MAX_ATTEMPTS:
        state[_LOCKED_UNTIL] = now + COOLDOWN_SECONDS


def require_authentication():
    """Stop unauthenticated Streamlit runs before they reach the terminal."""
    gated, credentials = _configuration()
    state = st.session_state
    if not gated:
        if _SESSION in state:
            state.clear()
        return False
    if credentials is not None and _SESSION in state:
        if hmac.compare_digest(state[_SESSION], _session_proof(credentials)):
            return True
    if _SESSION in state:
        state.clear()

    st.html('''<style>
    .st-key-terminal_login {margin-top: clamp(2rem, 12vh, 8rem);}
    .st-key-terminal_login [data-testid="stForm"] {
        background: #111a2b;
        border: 1px solid #263449;
        border-radius: 12px;
        padding: 1.5rem;
    }
    .st-key-terminal_login h1 {font-size: 1.35rem; padding: 0;}
    </style>''')
    with st.container(horizontal=True, horizontal_alignment='center'):
        with st.container(key='terminal_login', width=400):
            if credentials is None:
                st.error('Sign-in is unavailable. Ask the terminal owner to check its configuration.')
            else:
                with st.form('terminal_sign_in', clear_on_submit=True):
                    st.html('<h1>Terminal Sign In</h1>')
                    st.text_input('Username', key=_USERNAME)
                    st.text_input('Password', type='password', key=_PASSWORD)
                    st.form_submit_button('Sign In', type='primary', width='stretch', on_click=_submit)
                    remaining = ceil(state.get(_LOCKED_UNTIL, 0) - monotonic())
                    if remaining > 0:
                        units = 'second' if remaining == 1 else 'seconds'
                        st.error(f'Too many attempts. Try again in {remaining} {units}.')
                    elif _LOCKED_UNTIL not in state and state.get(_ATTEMPTS):
                        st.error('Invalid username or password.')
    st.stop()


def render_logout():
    st.button('Logout', key='terminal_logout', on_click=st.session_state.clear)
