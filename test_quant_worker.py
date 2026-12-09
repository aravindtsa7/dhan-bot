"""Offline tests for worker ownership, supervision and terminal health."""
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

import quant_ce_pe_basket as basket
import quant_live_ui as live_ui
import quant_manual_options as manual
import quant_worker as worker
from quant_publication import PublicationBusyError
from quant_worker_state import account_tag, read_worker_health, worker_health_issue, worker_lock, write_worker_health
from quant_workspace import watcher_enabled


REPO = Path(__file__).resolve().parent


def running_health(now):
    return dict(state='running', mode='external', heartbeat_at=now, last_reconciliation_at=now,
                reconciliation_status='ok', active_errors=[],
                quote_freshness={'status': 'idle'},
                broker_readiness={'account': account_tag('fixture-account'), 'status': 'ready'})


def run_command(*args):
    return subprocess.run([sys.executable, *map(str, args)], cwd=REPO, check=False, timeout=20,
                          capture_output=True, text=True, env={**os.environ, 'QUANT_UI_OFFLINE': '1'})


@pytest.mark.parametrize('shared', [False, True], ids=['same-ledger', 'different-ledgers-shared-lock'])
def test_only_one_process_can_own_risk_execution(tmp_path, monkeypatch, shared):
    owner = tmp_path / 'owner'
    contender = tmp_path / 'contender' if shared else owner
    if shared:
        monkeypatch.setenv('DHAN_BOT_WORKER_LOCK', str(tmp_path / 'shared.lock'))
    else:
        monkeypatch.delenv('DHAN_BOT_WORKER_LOCK', raising=False)
    with worker_lock(owner):
        write_worker_health(owner, running_health(time.time()))
        with pytest.raises(PublicationBusyError):
            basket.start_basket_monitor(contender)
        denied = run_command(REPO / 'quant_worker.py', '--root', contender)
        assert denied.returncode != 0
        assert 'executor is already running' in denied.stderr
        assert read_worker_health(owner)['state'] == 'running'
        if shared:
            assert read_worker_health(contender) is None
    with worker_lock(contender):
        pass


def test_worker_publishes_each_completed_cycle_and_preserves_reconciliation_timestamp(tmp_path, monkeypatch):
    stop = Event()
    monkeypatch.setattr(manual, '_credentials', lambda: ('fixture-account', 'private-token'))
    monkeypatch.setattr(worker, '_probe_broker', Mock(return_value='ready'))
    monkeypatch.setattr(basket, 'run_risk_cycle', Mock(side_effect=[[], ['Fixture reconciliation failed.']]))
    states = []

    def notify(message):
        health = read_worker_health(tmp_path)
        states.append((message, health))
        if message == 'WATCHDOG=1' and health['reconciliation_status'] == 'degraded':
            stop.set()

    with worker_lock(tmp_path):
        worker.run_owned_worker(tmp_path, stop, interval=.01, notify=notify)
    assert [name for name, _ in states] == ['READY=1', 'WATCHDOG=1', 'WATCHDOG=1', 'STOPPING=1']
    assert states[0][1]['state'] == 'starting'
    healthy, degraded = states[1][1], states[2][1]
    assert healthy['state'] == 'running'
    assert healthy['quote_freshness']['status'] == 'idle'
    assert healthy['broker_readiness']['status'] == 'ready'
    assert healthy['last_reconciliation_at'] == healthy['heartbeat_at']
    assert degraded['heartbeat_at'] >= healthy['heartbeat_at']
    assert degraded['last_reconciliation_at'] == healthy['last_reconciliation_at']
    assert degraded['active_errors'] == ['Fixture reconciliation failed.']
    assert read_worker_health(tmp_path)['state'] == 'stopped'
    assert 'private-token' not in (tmp_path / 'worker_health.json').read_text(encoding='utf-8')


def test_healthcheck_requires_current_owned_and_reconciled_worker(tmp_path):
    script = REPO / 'scripts' / 'check_worker_health.py'
    with worker_lock(tmp_path):
        write_worker_health(tmp_path, running_health(time.time()))
        assert run_command(script, '--root', tmp_path).returncode == 0
        write_worker_health(tmp_path, {**running_health(time.time()), 'reconciliation_status': 'degraded'})
        degraded = run_command(script, '--root', tmp_path)
        assert degraded.returncode != 0 and 'reconciliation is degraded' in degraded.stderr
        write_worker_health(tmp_path, running_health(time.time() - 120))
        stale = run_command(script, '--root', tmp_path)
        assert stale.returncode != 0 and 'heartbeat is stale' in stale.stderr
        write_worker_health(tmp_path, running_health(time.time()))
    unowned = run_command(script, '--root', tmp_path)
    assert unowned.returncode != 0 and 'execution lock' in unowned.stderr


def test_standalone_worker_emits_health_visible_to_other_processes(tmp_path, monkeypatch):
    monkeypatch.delenv('DHAN_BOT_WORKER_LOCK', raising=False)
    command = '''
from _thread import interrupt_main
from pathlib import Path
import sys
from threading import Thread
import time
from verify_offline_tests import _guard_loopback
import quant_worker

stop_file = Path(sys.argv.pop(1))

def stop_on_request():
    deadline = time.monotonic() + 25
    while not stop_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    interrupt_main()

_guard_loopback()
Thread(target=stop_on_request, daemon=True).start()
raise SystemExit(quant_worker.main())
'''
    stop_file = tmp_path / 'stop'
    process = subprocess.Popen([sys.executable, '-c', command, str(stop_file), '--root', str(tmp_path),
                                '--interval', '0.1'], cwd=REPO,
                               env=dict(os.environ, QUANT_UI_OFFLINE='1', DHAN_UI_AUTH_REQUIRED='1',
                                        DHAN_UI_USERNAME='', DHAN_UI_PASSWORD=''))
    try:
        deadline = time.monotonic() + 12
        while True:
            health = read_worker_health(tmp_path)
            assert process.poll() is None
            if health and health.get('state') == 'running':
                break
            assert time.monotonic() < deadline, 'Standalone worker did not publish its first completed cycle'
            time.sleep(0.05)
        assert health['pid'] > 0 and health['pid'] != os.getpid()
        assert health['broker_readiness']['status'] == 'offline'
        assert worker_health_issue(tmp_path, health) is None
        assert run_command(REPO / 'scripts' / 'check_worker_health.py', '--root', tmp_path).returncode == 0
    finally:
        stop_file.touch()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    assert process.returncode == 0
    assert read_worker_health(tmp_path)['state'] == 'stopped'
    with worker_lock(tmp_path):
        pass


def test_terminal_reads_external_worker_health_and_stays_read_only(tmp_path, monkeypatch):
    monkeypatch.delenv('DHAN_BOT_EMBEDDED_WATCHER', raising=False)
    monkeypatch.setenv('QUANT_UI_OFFLINE', '0')
    monkeypatch.setattr(live_ui, 'credentials', lambda: ('fixture-account', 'fixture-token'))
    monkeypatch.setattr(live_ui, 'background_reads', lambda: Mock(poll=Mock(return_value='203.0.113.3')))
    start = Mock(side_effect=AssertionError('The terminal must not start a worker by default'))
    monkeypatch.setattr(basket, 'start_basket_monitor', start)
    assert not watcher_enabled(tmp_path)
    script = ('from quant_live_ui import readiness, watcher\n'
              f'watcher({str(tmp_path)!r})\nreadiness({str(tmp_path)!r})\n')
    with worker_lock(tmp_path):
        write_worker_health(tmp_path, running_health(time.time()))
        app = AppTest.from_string(script).run()
        assert not app.exception
        body = app.get('html')[0].proto.body
        assert 'Worker heartbeat' in body and 'Last reconciliation' in body
        assert 'CONNECTED' in body and 'Verified' in body
        write_worker_health(tmp_path, {**running_health(time.time()), 'reconciliation_status': 'degraded',
                                       'active_errors': ['Fixture exit needs reconciliation.']})
        app.run()
    assert not app.exception
    assert 'DEGRADED' in app.get('html')[0].proto.body
    assert 'Fixture exit needs reconciliation.' in app.get('html')[0].proto.body
    start.assert_not_called()


def test_embedded_mode_is_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv('DHAN_BOT_EMBEDDED_WATCHER', raising=False)
    assert not watcher_enabled(tmp_path)
    monkeypatch.setenv('DHAN_BOT_EMBEDDED_WATCHER', '1')
    assert watcher_enabled(tmp_path)


def test_live_gate_recognizes_owned_external_worker(tmp_path):
    with worker_lock(tmp_path):
        write_worker_health(tmp_path, running_health(time.time()))
        assert basket.basket_monitor_status(tmp_path) == (True, None)
        assert manual.watcher_issue(tmp_path, time.time()) is None
    assert 'execution lock' in manual.watcher_issue(tmp_path, time.time())
