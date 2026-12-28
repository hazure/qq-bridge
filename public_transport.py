"""Direct public HTTP(S) only. Keep the hostname for Host, SNI and TLS checks."""
import http.client
import ipaddress
import socket
import time
import urllib.request
from functools import partial


FAKE_IP = ipaddress.ip_network('198.18.0.0/15')


class DestinationError(OSError):
    """Fixed reason codes only; never include URL or resolver output."""


def resolve(host, port, *, fake_host=None):
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise DestinationError('dns_resolve_failed') from exc
    if not rows:
        raise DestinationError('dns_resolve_failed')
    addresses = [ipaddress.ip_address(row[4][0]) for row in rows]
    if any(ip in FAKE_IP for ip in addresses):
        if not fake_host or host.lower() != fake_host or not all(ip in FAKE_IP for ip in addresses):
            raise DestinationError('fake_ip_denied')
    elif not all(public(ip) for ip in addresses):
        raise DestinationError('non-public destination')
    return rows


def public(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return ip.is_global and not (ip.is_reserved or ip.is_multicast or ip.is_loopback)


def connect(address, timeout, source_address, *, fake_host=None):
    # Revalidate the exact sockaddr used by connect, without a third lookup.
    rows = resolve(*address, fake_host=fake_host)
    error = None
    try:
        budget = None if timeout is None else max(0.0, float(timeout))
    except (TypeError, ValueError):
        budget = None
    deadline = None if budget is None else time.monotonic() + budget
    for family, kind, proto, _, target in rows:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if error is None:
                    error = TimeoutError('timed out')
                break
            sock_timeout = max(0.05, remaining)
        else:
            sock_timeout = timeout
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(sock_timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(target)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    if error is None:
        error = TimeoutError('timed out')
    raise error


class Direct(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, fake_host=None):
        super().__init__()
        self.fake_host = fake_host

    def _open(self, cls, req):
        def connection(*args, **kwargs):
            conn = cls(*args, **kwargs)
            conn._create_connection = partial(connect, fake_host=self.fake_host)
            return conn
        return self.do_open(connection, req)

    def http_open(self, req):
        return self._open(http.client.HTTPConnection, req)

    def https_open(self, req):
        return self._open(http.client.HTTPSConnection, req)


def opener(no_redirect, *, fake_host=None):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Direct(fake_host), no_redirect)
