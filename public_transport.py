"""Direct public HTTP(S) only. Keep the hostname for Host, SNI and TLS checks."""
import http.client
import ipaddress
import socket
import urllib.request


def public(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return ip.is_global and not (ip.is_reserved or ip.is_multicast or ip.is_loopback)


def connect(address, timeout, source_address):
    # Revalidate the exact sockaddr used by connect, without a third lookup.
    rows = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    if not rows or not all(public(row[4][0]) for row in rows):
        raise OSError('non-public destination')
    error = None
    for family, kind, proto, _, target in rows:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(target)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
    raise error


class Direct(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def _open(self, cls, req):
        def connection(*args, **kwargs):
            conn = cls(*args, **kwargs)
            conn._create_connection = connect
            return conn
        return self.do_open(connection, req)

    def http_open(self, req):
        return self._open(http.client.HTTPConnection, req)

    def https_open(self, req):
        return self._open(http.client.HTTPSConnection, req)


def opener(no_redirect):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Direct(), no_redirect)
