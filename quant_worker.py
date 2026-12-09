"""Headless supervision of the existing live execution loop."""
import argparse
import logging
import math
import os
from pathlib import Path
import signal
import socket
from threading import Event
import time

from quant_publication import PublicationBusyError
from quant_worker_state import account_tag, read_worker_health, write_worker_health, worker_lock
from quant_workspace import trading_root


BROKER_PROBE_SECONDS = 15
_log = logging.getLogger(__name__)


def notify_systemd(message):
    address = os.getenv('NOTIFY_SOCKET')
    if not address:
        return
    if message == 'WATCHDOG=1':
        if not os.getenv('WATCHDOG_USEC') or os.getenv('WATCHDOG_PID', str(os.getpid())) != str(os.getpid()):
            return
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
        notifier.sendto(message.encode('utf-8'), address)


def _probe_broker(credentials):
    from quant_manual_options import _broker_order_book

    if os.getenv('QUANT_UI_OFFLINE') == '1':
        return 'offline'
    if not all(credentials):
        return 'missing_credentials'
    try:
        _broker_order_book(credentials)
    except (OSError, ValueError):
        return 'unverified'
    return 'ready'


def run_owned_worker(root, stop, *, interval=1.0, mode='external', notify=None):
    """Run only while the caller owns the risk-worker lock."""
    from quant_ce_pe_basket import run_risk_cycle, worker_telemetry
    from quant_manual_options import _credentials

    root = Path(root).resolve()
    previous = read_worker_health(root) or {}
    previous_broker = previous.get('broker_readiness') or {}
    last_account = previous_broker.get('account') if isinstance(previous_broker, dict) else None
    health = {'state': 'starting', 'mode': mode, 'pid': os.getpid(), 'heartbeat_at': time.time(),
              'last_reconciliation_at': previous.get('last_reconciliation_at'),
              'reconciliation_status': 'starting', 'quote_freshness': {'status': 'unknown'},
              'active_errors': [], 'broker_readiness': {'status': 'checking'}, 'marks': {}, 'manual_errors': {}}
    write_worker_health(root, health)
    if notify:
        notify('READY=1')
    last_credentials = None
    next_broker_probe = 0
    was_degraded = False
    try:
        while not stop.is_set():
            started = time.monotonic()
            cycle_errors = run_risk_cycle(root)
            credentials = _credentials()
            client, token = credentials
            current_account = account_tag(client)
            if current_account != last_account:
                health['last_reconciliation_at'] = None
                last_account = current_account
            if credentials != last_credentials or time.monotonic() >= next_broker_probe:
                status = _probe_broker(credentials)
                health['broker_readiness'] = {'status': status, 'checked_at': time.time(),
                                              'account': current_account}
                next_broker_probe = time.monotonic() + BROKER_PROBE_SECONDS
                last_credentials = client, token
            now = time.time()
            telemetry = worker_telemetry(root, client, now)
            errors = cycle_errors + telemetry['active_errors']
            if health['broker_readiness']['status'] not in ('ready', 'offline'):
                errors.append('Worker could not verify Dhan order-book access.')
            degraded = bool(errors)
            if degraded and not was_degraded:
                _log.warning('Risk worker reconciliation degraded (%d issues). See worker health.', len(errors))
            was_degraded = degraded
            health.update(telemetry)
            health.update(state='running', heartbeat_at=now, active_errors=list(dict.fromkeys(errors)),
                          reconciliation_status='degraded' if degraded else 'ok')
            if not degraded:
                health['last_reconciliation_at'] = now
            write_worker_health(root, health)
            if notify:
                notify('WATCHDOG=1')
            stop.wait(max(0, interval - (time.monotonic() - started)))
    finally:
        health.update(state='stopped', reconciliation_status='stopped')
        write_worker_health(root, health)
        if notify:
            notify('STOPPING=1')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=trading_root(), help='Trading ledger and worker health directory.')
    parser.add_argument('--interval', type=float, default=1.0, help='Time between risk cycles in seconds.')
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error('--interval must be finite and positive')
    os.environ['QUANT_TRADING_ROOT'] = str(args.root.resolve())
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        with worker_lock(args.root):
            _log.info('Risk worker owns the execution lock at %s', args.root.resolve())
            run_owned_worker(args.root, stop, interval=args.interval, notify=notify_systemd)
    except PublicationBusyError:
        _log.error('Risk worker lock is held. An executor is already running for this ledger or shared lock.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
