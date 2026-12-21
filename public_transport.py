"""Direct public HTTP(S) only. Keep the hostname for Host, SNI and TLS checks."""
import http.client
import ipaddress
import logging
import socket
import urllib.request
from functools import partial


FAKE_IP = ipaddress.ip_network('198.18.0.0/15')


class DestinationError(OSError):
    """Fixed reason codes only; never include URL or resolver output."""


def resolve_host(host, *, fake_host=None):
    try:
        rows = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise DestinationError('dns_resolve_failed') from exc
    if not rows:
        raise DestinationError('dns_resolve_failed')
    addresses = [ipaddress.ip_address(row[4][0]) for row in rows]
    if any(ip in FAKE_IP for ip in addresses):
        if not fake_host or host.lower() != fake_host or not all(ip in FAKE_IP for ip in addresses):
            raise DestinationError('fake_ip_denied')
    elif any(is_blocked_ip(ip) for ip in addresses):
        raise DestinationError('non-public destination')
    return addresses


def is_blocked_ip(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return (not ip.is_global or ip.is_private or ip.is_reserved or ip.is_multicast
            or ip.is_loopback or ip.is_link_local or ip.is_unspecified
            or (ip.version == 6 and (ip.is_site_local or ip in ipaddress.ip_network('3fff::/20'))))


def connect(address, timeout, source_address, *, fake_host=None, pinned=None):
    host, port = address
    if pinned is None:
        addresses = resolve_host(host, fake_host=fake_host)
    else:
        expected, addresses = pinned
        if address != expected:
            raise DestinationError('blocked_ip')
    error = None
    for resolved_ip in addresses:
        family = socket.AF_INET if resolved_ip.version == 4 else socket.AF_INET6
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect((str(resolved_ip), port))
            if pinned is not None:
                connected_ip = ipaddress.ip_address(sock.getpeername()[0])
                if connected_ip != resolved_ip:
                    logging.getLogger('qq-bridge').warning('peer_mismatch policy=relaxed redacted_fields=ip')
                    raise DestinationError('blocked_ip')
            return sock
        except DestinationError:
            sock.close()
            raise
        except OSError as exc:
            error = exc
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise error or DestinationError('dns_resolve_failed')


class Direct(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, fake_host=None, pinned=None):
        super().__init__()
        self.fake_host = fake_host
        self.pinned = pinned

    def _open(self, cls, req):
        def connection(*args, **kwargs):
            conn = cls(*args, **kwargs)
            conn._create_connection = partial(connect, fake_host=self.fake_host, pinned=self.pinned)
            return conn
        return self.do_open(connection, req)

    def http_open(self, req):
        return self._open(http.client.HTTPConnection, req)

    def https_open(self, req):
        return self._open(http.client.HTTPSConnection, req)


def opener(no_redirect, *, fake_host=None, pinned=None):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Direct(fake_host, pinned), no_redirect)
