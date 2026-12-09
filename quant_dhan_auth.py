"""Read broker credentials without retaining stale dotenv values in the process."""
import base64
from functools import lru_cache
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from dotenv import dotenv_values, set_key

from quant_publication import _replace, _sync_directory, serialized_file_lock

ENV_FILE = Path(__file__).resolve().with_name('.env')
AUTH_CODES = frozenset(('DH-901', '807', '808', '809', '810', 'HTTP-401'))
_failed_at = {}


@lru_cache(maxsize=8)
def _read_env(path, signature):
    return dotenv_values(path, interpolate=False, encoding='utf-8-sig')


def settings(path=ENV_FILE):
    path = Path(path).resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        return os.environ.copy()
    return {**os.environ, **_read_env(path, (info.st_mtime_ns, info.st_size, info.st_ino))}


def credentials(path=ENV_FILE):
    values = settings(path)
    return tuple((values.get(key) or '').strip() for key in ('DHAN_CLIENT_ID', 'DHAN_ACCESS_TOKEN'))


def token_expiry(token):
    try:
        payload = token.split('.')[1]
        data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        return int(data['exp'])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _persist_token(path, token):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as target:
            if path.exists():
                with path.open('rb') as source:
                    shutil.copyfileobj(source, target)
        # python-dotenv 1.2 preserves an existing file's metadata during update.
        set_key(str(tmp), 'DHAN_ACCESS_TOKEN', token)
        with tmp.open('r+b') as stream:
            os.fsync(stream.fileno())
        _replace(tmp, path)
        _sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def refresh_access_token(client_id, current_token='', env_file=None, emit=None):
    """Use a replacement token from disk, or mint and durably share one via TOTP."""
    path = Path(env_file or ENV_FILE).resolve()
    with serialized_file_lock(path.with_name(path.name + '.lock')):
        values = settings(path)
        configured_id = (values.get('DHAN_CLIENT_ID') or '').strip()
        token = (values.get('DHAN_ACCESS_TOKEN') or '').strip()
        pin = (values.get('DHAN_PIN') or '').strip()
        secret = (values.get('DHAN_TOTP_SECRET') or '').strip()
        if not client_id or (configured_id and configured_id != client_id):
            return None
        expiry = token_expiry(token)
        if token and token != current_token and (expiry is None or expiry > time.time() + 15):
            return token
        if not (pin and secret) or time.monotonic() - _failed_at.get(path, float('-inf')) < 30:
            return None
        import pyotp
        from step1_health_check import CheckError, new_access_token

        try:
            token = new_access_token(client_id, pin, pyotp.TOTP(secret))
            _persist_token(path, token)
        except (CheckError, OSError, ValueError):
            _failed_at[path] = time.monotonic()
            if emit:
                emit('AUTH TOTP refresh failed. Check Dhan credentials and .env write access.')
            return None
        _failed_at.pop(path, None)
        if emit:
            emit('AUTH access token refreshed via TOTP and saved to .env')
        return token
