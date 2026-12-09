"""Verify authentication and navigation with disposable credentials."""
import builtins
from pathlib import Path
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

import quant_auth


USERNAME = 'fixture-owner'
PASSWORD = 'fixture-π-password'
TERMINAL = Path(__file__).with_name('quant_ui.py')
SETTINGS = ('DHAN_UI_USERNAME', 'DHAN_UI_PASSWORD', 'DHAN_UI_AUTH_REQUIRED', 'DHAN_UI_AUTH_ENABLED')


@pytest.fixture(autouse=True)
def isolated_credentials(tmp_path, monkeypatch):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(quant_auth, 'ENV_FILE', tmp_path / '.env')


@pytest.fixture
def login_screen():
    quant_auth.ENV_FILE.write_text(f'DHAN_UI_USERNAME={USERNAME}\nDHAN_UI_PASSWORD={PASSWORD}\n', encoding='utf-8')
    return AppTest.from_string('from quant_auth import require_authentication, render_logout\n'
                               'require_authentication()\n'
                               'import streamlit as st\n'
                               'with st.sidebar:\n'
                               '    render_logout()\n'
                               'st.write("Authenticated workspace")\n').run()


def sign_in(app, username=USERNAME, password=PASSWORD):
    app.text_input[0].input(username)
    app.text_input[1].input(password)
    app.button[0].click().run()
    assert not app.exception


def test_sign_in_unlocks_real_terminal_from_dotenv(tmp_path, monkeypatch):
    quant_auth.ENV_FILE.write_text(f'DHAN_UI_USERNAME={USERNAME}\nDHAN_UI_PASSWORD={PASSWORD}\n', encoding='utf-8')
    monkeypatch.setenv('QUANT_TRADING_ROOT', str(tmp_path / 'trading'))
    app = AppTest.from_file(str(TERMINAL), default_timeout=45).run()
    assert not app.exception and not app.sidebar.radio
    assert [field.label for field in app.text_input] == ['Username', 'Password']
    assert all(not field.value for field in app.text_input)
    assert app.text_input[1].proto.type == app.text_input[1].proto.PASSWORD
    sign_in(app)
    assert app.sidebar.radio[0].label == 'Navigation'
    assert app.sidebar.button(key='terminal_logout').label == 'Logout'


def test_invalid_password_or_username_keeps_the_terminal_locked(login_screen):
    sign_in(login_screen, password='incorrect')
    assert login_screen.error[0].value == 'Invalid username or password.'
    assert not login_screen.sidebar.button
    assert all(not field.value for field in login_screen.text_input)
    sign_in(login_screen, username='incorrect')
    assert login_screen.error[0].value == 'Invalid username or password.'
    assert not login_screen.sidebar.button


@pytest.mark.parametrize('settings', [
    {'DHAN_UI_AUTH_REQUIRED': '1', 'DHAN_UI_AUTH_ENABLED': '0'},
    {'DHAN_UI_AUTH_ENABLED': '1'},
    {'DHAN_UI_USERNAME': USERNAME},
])
def test_missing_credentials_fail_closed_before_trading_imports(settings, monkeypatch):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    original_import = builtins.__import__
    trading_imports = []

    def track_import(name, *args, **kwargs):
        if name in ('quant_lake', 'quant_live_ui', 'quant_backtester', 'quant_mcx_options_ui'):
            trading_imports.append(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', track_import)
    app = AppTest.from_file(str(TERMINAL))
    app.session_state['page'] = 'MCX Options'
    app.run()
    assert not app.exception and not app.sidebar.radio and not app.button
    assert 'Sign-in is unavailable' in app.error[0].value
    assert not trading_imports


def test_brute_force_cooldown_blocks_even_valid_credentials(login_screen, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(quant_auth, 'monotonic', clock)
    for _ in range(4):
        sign_in(login_screen, password='incorrect')
        assert login_screen.error[0].value == 'Invalid username or password.'
    sign_in(login_screen, password='incorrect')
    assert login_screen.error[0].value == 'Too many attempts. Try again in 30 seconds.'
    clock.return_value = 129.0
    sign_in(login_screen)
    assert login_screen.error[0].value == 'Too many attempts. Try again in 1 second.'
    assert not login_screen.sidebar.button
    clock.return_value = 130.0
    sign_in(login_screen)
    assert login_screen.sidebar.button(key='terminal_logout')


def test_logout_clears_session_state_and_returns_to_sign_in(login_screen):
    sign_in(login_screen)
    login_screen.session_state['sensitive_ticket'] = 'local-order-details'
    login_screen.sidebar.button(key='terminal_logout').click().run()
    assert not login_screen.exception and not login_screen.sidebar.button
    assert 'sensitive_ticket' not in login_screen.session_state
    assert all(not field.value for field in login_screen.text_input)
    login_screen.run()
    assert login_screen.button[0].label == 'Sign In'


def test_environment_credentials_override_dotenv_and_relock_session(login_screen, monkeypatch):
    sign_in(login_screen)
    monkeypatch.setenv('DHAN_UI_PASSWORD', 'rotated-fixture-password')
    login_screen.run()
    assert login_screen.button[0].label == 'Sign In'
    sign_in(login_screen)
    assert login_screen.error[0].value == 'Invalid username or password.'
    sign_in(login_screen, password='rotated-fixture-password')
    assert login_screen.sidebar.button(key='terminal_logout')
