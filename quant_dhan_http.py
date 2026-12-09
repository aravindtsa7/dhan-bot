"""Bounded, direct Dhan HTTPS transport shared by trading and auth."""
import ipaddress
import os
import socket
from threading import local

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util.connection import create_connection


def ipv4_only():
    return os.getenv('DHAN_IPV4_ONLY', '1').strip().lower() not in ('0', 'false', 'no', 'off')


class IPv4Connection(HTTPSConnection):
    def _new_conn(self):
        try:
            addresses = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise NameResolutionError(self.host, self, exc) from exc
        last_error = None
        for address in dict.fromkeys(row[4][0] for row in addresses):
            try:
                # Keep the original DNS name for TLS SNI and certificate verification.
                return create_connection((address, self.port), self.timeout,
                                         source_address=self.source_address, socket_options=self.socket_options)
            except OSError as exc:
                last_error = exc
                if isinstance(exc, TimeoutError):
                    raise ConnectTimeoutError(self, f'Connection to {self.host} timed out') from exc
        raise NewConnectionError(self, f'IPv4 connection to {self.host} failed') from last_error


class IPv4Pool(HTTPSConnectionPool):
    ConnectionCls = IPv4Connection


class IPv4Adapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            **self.poolmanager.pool_classes_by_scheme, 'https': IPv4Pool}


def session():
    transport = requests.Session()
    transport.trust_env = False
    if ipv4_only():
        transport.mount('https://', IPv4Adapter())
    return transport


_threads = local()


def request(method, url, *, timeout=3, **kwargs):
    if os.getenv('QUANT_UI_OFFLINE') == '1':
        raise requests.ConnectionError('Dhan HTTP is disabled in this process')
    use_ipv4 = ipv4_only()
    if getattr(_threads, 'ipv4', None) != use_ipv4:
        previous = getattr(_threads, 'session', None)
        if previous is not None:
            previous.close()
        _threads.session = session()
        _threads.ipv4 = use_ipv4
    return _threads.session.request(method, url, timeout=timeout, allow_redirects=False, **kwargs)


def public_ipv4():
    # Use the same IPv4 transport even if Dhan has been explicitly configured
    # for dual stack, so this diagnostic can only display an IPv4 address.
    with requests.Session() as transport:
        transport.trust_env = False
        transport.mount('https://', IPv4Adapter())
        answer = transport.get('https://checkip.amazonaws.com', timeout=3, allow_redirects=False)
        answer.raise_for_status()
        return str(ipaddress.IPv4Address(answer.text.strip()))
