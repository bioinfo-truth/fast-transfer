"""Credential-free public HTTPS GET, with per-hop DNS checks and pinned sockets."""
from email.utils import formatdate, parsedate_to_datetime
import http.client
import math
import ipaddress
import socket
import ssl
import time
import urllib.parse

from .intake import InputProblem, public_url


MAX_RETRY_AFTER = 86400


def _retry_delay(value):
    """Normalize only delta-seconds or an unambiguous IMF-fixdate. Never log headers."""
    if value is None:
        return 0
    if not isinstance(value, str) or len(value) > 64:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        delay = int(value)
    else:
        try:
            instant = parsedate_to_datetime(value)
            if instant.tzinfo is None or formatdate(instant.timestamp(), usegmt=True) != value:
                return None
            delay = max(0, math.ceil(instant.timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return delay if delay <= MAX_RETRY_AFTER else None


class SourceHTTPStatus(InputProblem):
    """Keep the generic public error code for non-relay download callers."""
    def __init__(self, response):
        super().__init__('source_http_status', 'manual_review')
        self.http_status = response.status
        self.retry_after = _retry_delay(response.getheader('Retry-After'))


def public_addresses(host):
    try:
        results = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(row[4][0] for row in results))
        if not addresses or any(not ipaddress.ip_address(x).is_global
                                or ipaddress.ip_address(x).is_multicast for x in addresses):
            raise InputProblem('nonpublic_dns_result')
        return addresses
    except (socket.gaierror, ValueError) as exc:
        if isinstance(exc, InputProblem):
            raise
        raise InputProblem('dns_lookup_failed', 'manual_review') from None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, timeout):
        super().__init__(host, port=443, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        # Never resolve the hostname a second time; retain its SNI/certificate checks.
        sock = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def open_public(url, deadline, max_redirects=3, *, byte_range=None, if_match=None):
    """Caller must close both returned response and connection. No env proxy/auth."""
    headers = {'User-Agent': 'fast-transfer-mvp/0.1', 'Accept-Encoding': 'identity'}
    if byte_range is not None:
        if (type(byte_range) is not tuple or len(byte_range)!=2
                or any(type(x) is not int for x in byte_range)
                or not 0<=byte_range[0]<=byte_range[1]<2**63):
            raise InputProblem('source_range_invalid')
        headers['Range'] = 'bytes=%d-%d' % byte_range
    if if_match is not None:
        if (byte_range is None or type(if_match) is not str or not 2<=len(if_match)<=1024
                or not if_match.startswith('"') or not if_match.endswith('"')
                or any(ord(c)<33 or ord(c)>126 or c=='"' for c in if_match[1:-1])):
            raise InputProblem('source_validator_invalid')
        headers['If-Match'] = if_match
    seen = set()
    for hop in range(max_redirects + 1):
        u = public_url(url)
        if url in seen:
            raise InputProblem('redirect_loop')
        seen.add(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InputProblem('download_deadline', 'manual_review')
        addresses = public_addresses(u.hostname)
        connection = PinnedHTTPSConnection(u.hostname, addresses[0], min(30, remaining))
        response = None
        try:
            target = urllib.parse.urlunsplit(('', '', u.path or '/', '', ''))
            connection.request('GET', target, headers=headers)
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                if not location:
                    raise InputProblem('redirect_location_missing')
                if len(location) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 for c in location) or '\\' in location:
                    raise InputProblem('invalid_redirect_location')
                if hop == max_redirects:
                    raise InputProblem('too_many_redirects')
                # Validate before attempting the next request, including cross-host hops.
                url = urllib.parse.urljoin(url, location)
                public_url(url)
                response.close()
                connection.close()
                continue
            if response.status in (401, 403):
                raise InputProblem('source_access_denied', 'manual_review')
            if response.status == 412:
                raise InputProblem('source_changed', 'manual_review')
            if response.status != (206 if byte_range is not None else 200):
                raise SourceHTTPStatus(response)
            return response, connection, hop
        except BaseException:
            if response is not None:
                response.close()
            connection.close()
            raise
    raise InputProblem('too_many_redirects')
