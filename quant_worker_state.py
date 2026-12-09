"""Durable health and ownership for the execution worker."""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import time

from quant_publication import PublicationBusyError, _file_lock, _json


HEALTH_FILE = 'worker_health.json'
HEALTH_VERSION = 1
WATCHER_MAX_AGE = 20
QUOTE_MAX_AGE = 5


def worker_lock_path(root):
    return Path(root).resolve() / '.publication' / 'risk-worker.lock'


@contextmanager
def worker_lock(root):
    """Acquire the execution lock without waiting or disturbing its current owner."""
    local = worker_lock_path(root)
    shared = os.getenv('DHAN_BOT_WORKER_LOCK')
    with ExitStack() as locks:
        locks.enter_context(_file_lock(local, timeout=0))
        if shared and (path := Path(shared).resolve()) != local:
            locks.enter_context(_file_lock(path, timeout=0))
        yield


def _worker_owns_lock(root):
    path = worker_lock_path(root)
    if not path.is_file():
        return False
    try:
        with _file_lock(path, timeout=0):
            return False
    except PublicationBusyError:
        return True
    except OSError:
        return False


def account_tag(client):
    return hashlib.sha256(client.encode('utf-8')).hexdigest() if client else None


def is_fresh(timestamp, now, max_age):
    return (isinstance(timestamp, (float, int)) and not isinstance(timestamp, bool)
            and 0 <= timestamp <= 253402300799 and 0 <= now - timestamp <= max_age)


def write_worker_health(root, health):
    _json(Path(root) / HEALTH_FILE, {'version': HEALTH_VERSION, **health})


def read_worker_health(root):
    try:
        health = json.loads((Path(root) / HEALTH_FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(health, dict) or health.get('version') != HEALTH_VERSION:
        return None
    return health


def worker_health_issue(root, health, *, now=None, max_age=WATCHER_MAX_AGE):
    now = time.time() if now is None else now
    if not health or health.get('state') != 'running':
        return 'The risk worker is stopped or has not completed its first cycle.'
    if not is_fresh(health.get('heartbeat_at'), now, max_age):
        return 'The risk worker heartbeat is stale.'
    if not _worker_owns_lock(root):
        return 'The risk worker no longer owns the execution lock.'
    if health.get('reconciliation_status') != 'ok':
        errors = health.get('active_errors')
        detail = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], str) else ''
        return f'Worker reconciliation is degraded. {detail}'.rstrip()
    if not is_fresh(health.get('last_reconciliation_at'), now, max_age):
        return 'Worker reconciliation is stale.'
    return None


def worker_marks(root, book, now):
    """Read a worker's fresh display marks without supplying inputs to its loop."""
    health = read_worker_health(root)
    if not health or health.get('state') != 'running' or not is_fresh(health.get('heartbeat_at'), now, WATCHER_MAX_AGE):
        return 0, {}
    books = health.get('marks')
    snapshot = books.get(book) if isinstance(books, dict) else None
    if not isinstance(snapshot, dict) or not is_fresh(snapshot.get('observed_at'), now, QUOTE_MAX_AGE):
        return 0, {}
    rows = snapshot.get('prices')
    if not isinstance(rows, list):
        return 0, {}
    prices = {}
    for row in rows:
        if (isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
                and isinstance(row[1], str) and isinstance(row[2], (int, float))
                and not isinstance(row[2], bool) and math.isfinite(row[2]) and row[2] > 0):
            prices[row[0], row[1]] = row[2]
    return snapshot['observed_at'], prices
