"""Run unittest and pytest cases offline, with a fresh 90s subprocess per module."""
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
TIMEOUT = 90


def _guard_loopback():
    blocked = []

    def check(host):
        if host in ('localhost', b'localhost'):
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        blocked.append(True)
        raise AssertionError('External network access is forbidden during offline tests')

    def check_address(address):
        if isinstance(address, tuple):
            check(address[0])
        elif isinstance(address, (str, bytes)) and hasattr(socket, 'AF_UNIX'):
            return
        else:
            check(address)

    def guarded_connect(call):
        def connect(sock, address):
            check_address(address)
            return call(sock, address)
        return connect

    def guarded_dns(call):
        def resolve(host, *args, **kwargs):
            check(host)
            return call(host, *args, **kwargs)
        return resolve

    original_sendto = socket.socket.sendto

    def sendto(sock, data, *args):
        check_address(args[-1])
        return original_sendto(sock, data, *args)

    socket.socket.connect = guarded_connect(socket.socket.connect)
    socket.socket.connect_ex = guarded_connect(socket.socket.connect_ex)
    socket.socket.sendto = sendto
    for name in ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'gethostbyaddr'):
        setattr(socket, name, guarded_dns(getattr(socket, name)))
    return blocked


def _run_child(targets):
    blocked = _guard_loopback()
    import pytest

    result = pytest.main(['-q', '-p', 'no:cacheprovider', *targets])
    print(f'External network attempts: {len(blocked)}', flush=True)
    return int(result != 0 or bool(blocked))


def _target(name):
    path, separator, case = name.partition('::')
    if not path.endswith('.py'):
        path += '.py'
    return path + separator + case


def _run_module(target):
    environment = dict(os.environ, QUANT_UI_OFFLINE='1', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONIOENCODING='utf-8')
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--child', target],
                                cwd=ROOT, env=environment, capture_output=True,
                                encoding='utf-8', errors='replace', timeout=TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b'').decode('utf-8', errors='replace')
        return target, 1, f'{output}\nTimed out after {TIMEOUT}s.'
    return target, result.returncode, result.stdout + result.stderr


def main(names=None):
    targets = [_target(name) for name in names] if names else sorted(path.name for path in ROOT.glob('test_*.py'))
    failed = False
    with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        for target, code, output in pool.map(_run_module, targets):
            print(f'\n{target}\n{output.rstrip()}', flush=True)
            failed |= bool(code)
    return int(failed)


if __name__ == '__main__':
    args = sys.argv[1:]
    raise SystemExit(_run_child(args[1:]) if args[:1] == ['--child'] else main(args))
