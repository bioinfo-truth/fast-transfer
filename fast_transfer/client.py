"""Small client for the private order API. No worker or cloud credentials."""
import http.client
import json
import os
from pathlib import Path
import re
import stat
import urllib.parse

from .intake import InputProblem, MAX_MANIFEST_BYTES

STATES = ('admitting', 'ready', 'paused', 'held', 'transfer_complete',
          'handoff_exporting', 'handoff_ready')
PHASES = ('queued', 'reserved', 'staging', 'staged', 'uploading', 'committed',
          'verified', 'cleaning', 'done', 'held')
HTTP_ERRORS = {400: 'order_invalid', 401: 'unauthorized', 403: 'forbidden',
               404: 'order_missing', 409: 'order_conflict', 413: 'manifest_too_large'}


def read_token(path):
    if not path:
        raise InputProblem('token_file_required')
    try:
        fd = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 130):
                raise InputProblem('invalid_token_file')
            token = stream.read(131).rstrip(b'\r\n')
    except OSError:
        raise InputProblem('invalid_token_file') from None
    if not re.fullmatch(rb'[A-Za-z0-9_-]{32,128}', token):
        raise InputProblem('invalid_token_file')
    return token


def connection(api):
    # One origin, no redirects, no proxy discovery. Only numeric loopback may use HTTP.
    if not re.fullmatch(r'https?://(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?/?', api):
        raise InputProblem('invalid_api_origin')
    try:
        url = urllib.parse.urlsplit(api)
        port = url.port
    except ValueError:
        raise InputProblem('invalid_api_origin') from None
    if port == 0 or not url.hostname:
        raise InputProblem('invalid_api_origin')
    if url.scheme == 'https':
        return http.client.HTTPSConnection(url.hostname, port, timeout=15)
    if url.hostname not in ('127.0.0.1', '::1'):
        raise InputProblem('api_https_required')
    return http.client.HTTPConnection(url.hostname, port, timeout=15)


def count(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise InputProblem('invalid_api_response')
    return value


def order_view(value):
    """Project server responses onto displayable fields, including for --json."""
    state, files = value.get('state'), value.get('files')
    if (state not in STATES or not isinstance(files, list) or len(files) > 50
            or (not files and state != 'admitting')):
        raise InputProblem('invalid_api_response')
    rows = []
    for index, row in enumerate(files):
        if (not isinstance(row, dict) or count(row.get('index')) != index
                or row.get('phase') not in PHASES or not isinstance(row.get('confirmed_parts'), dict)):
            raise InputProblem('invalid_api_response')
        parts = row['confirmed_parts']
        rows.append({'index': index, 'phase': row['phase'],
                     'reserved_bytes': count(row.get('reserved_bytes')),
                     'r2_parts': count(parts.get('r2_part', 0)),
                     'baidu_parts': count(parts.get('baidu_part', 0)),
                     'nas_verified': row.get('nas_verified') is True})
    return {'status': 'observed', 'request_id': value['request_id'], 'state': state,
            'files': rows, 'completed': sum(r['phase'] == 'done' for r in rows),
            'nas_delivered': value.get('nas_delivered') is True and bool(rows)
            and all(r['nas_verified'] and r['phase'] == 'done' for r in rows),
            'delivered': value.get('delivered') is True}


def valid_id(order):
    return isinstance(order, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', order) is not None


def request(api, token_file, order, manifest=None):
    if not valid_id(order):
        raise InputProblem('invalid_order_id')
    payload = None
    if manifest is not None:
        payload = json.dumps(manifest, separators=(',', ':'), allow_nan=False).encode()
        if len(payload) > MAX_MANIFEST_BYTES:
            raise InputProblem('manifest_too_large')
    conn = connection(api)
    try:
        headers = {'Authorization': b'Bearer ' + read_token(token_file),
                   'Content-Type': 'application/json'}
        conn.request('GET' if payload is None else 'PUT', '/v1/orders/' + order, payload, headers)
        response = conn.getresponse()
        if response.status != 200 and not (payload is not None and response.status == 202):
            code = HTTP_ERRORS.get(response.status, 'unexpected_http_status')
            if response.status >= 500:
                raise InputProblem('service_unavailable', 'manual_review')
            raise InputProblem(code)
        body = response.read(65537)
        if len(body) > 65536:
            raise InputProblem('invalid_api_response')
        value = json.loads(body)
        if not isinstance(value, dict) or value.get('request_id') != order:
            raise InputProblem('invalid_api_response')
        if payload is None:
            return order_view(value)
        created = response.status == 202
        if value.get('created') is not created:
            raise InputProblem('invalid_api_response')
        return {'status': 'queued' if created else 'already_queued', 'request_id': order,
                'created': created, 'delivered': False}
    except InputProblem:
        raise
    except (OSError, http.client.HTTPException):
        raise InputProblem('api_unreachable', 'manual_review') from None
    except (ValueError, RecursionError):
        raise InputProblem('invalid_api_response') from None
    finally:
        conn.close()
