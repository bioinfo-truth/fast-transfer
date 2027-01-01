"""Optional S3 destination. One conditional PUT at most, verified by streaming GET."""

import base64
import hashlib
import ipaddress
import re
from contextlib import closing, suppress
from urllib.parse import urlsplit

from .intake import InputProblem

MAX_PUT_BYTES = 5_000_000_000
READ_BLOCK = 1024**2
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _fail(reason):
    raise InputProblem(reason, "manual_review") from None


def _endpoint_ok(value):
    if not isinstance(value, str) or not value.isascii() or len(value) > 512:
        return False
    if any(ord(c) <= 32 or ord(c) == 127 or c in "@?#%\\" for c in value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if (
            url.scheme != "https"
            or not host
            or url.path not in ("", "/")
            or url.port == 0
            or url.netloc.endswith(":")
        ):
            return False
        if ":" in host:
            ipaddress.IPv6Address(host)
            return url.netloc.lower() == f"[{host}]" + (f":{url.port}" if url.port else "")
        return len(host) <= 253 and all(DNS_LABEL.fullmatch(label) for label in host.split("."))
    except ValueError:
        return False


def validate(bucket, key, endpoint=None, region=None):
    """Check address syntax only. Do not load the SDK, credentials, DNS or a profile."""
    if (
        not isinstance(bucket, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        or not all(DNS_LABEL.fullmatch(part) for part in bucket.split("."))
        or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", bucket)
        or bucket.startswith(("xn--", "sthree-", "amzn-s3-demo-"))
        or bucket.endswith(("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3"))
    ):
        raise InputProblem("invalid_s3_bucket")
    if (
        not isinstance(key, str)
        or not key.isprintable()
        or "\\" in key
        or any(part in ("", ".", "..") for part in key.split("/"))
        or len(key.encode("utf-8")) > 1024
    ):
        raise InputProblem("invalid_s3_key")
    if endpoint is not None and not _endpoint_ok(endpoint):
        raise InputProblem("invalid_s3_endpoint")
    if region is not None and (not isinstance(region, str) or not DNS_LABEL.fullmatch(region)):
        raise InputProblem("invalid_s3_region")


def _guard_transport(endpoint, *, read_only=False):
    # S3 region redirects are separate from ordinary SDK retries. This client
    # belongs to exactly one file, so never let a second PUT reach the wire.
    sent = False
    origin = urlsplit(endpoint) if endpoint else None

    def guard(request, **kwargs):
        nonlocal sent
        url = urlsplit(request.url)
        if (
            url.scheme != "https"
            or url.username is not None
            or (origin and (url.hostname, url.port or 443) != (origin.hostname, origin.port or 443))
            or request.method not in ("GET", "PUT")
            or (read_only and request.method != "GET")
        ):
            _fail("s3_unexpected_endpoint")
        if request.method == "PUT":
            if sent or request.headers.get("If-None-Match") not in ("*", b"*"):
                _fail("s3_write_unknown")
            sent = True

    return guard


def _client(endpoint, region, *, read_only=False):
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        _fail("s3_sdk_unavailable")
    try:
        config = Config(
            signature_version="s3v4",
            ignore_configured_endpoint_urls=True,
            retries={"mode": "standard", "total_max_attempts": 1},
            connect_timeout=10,
            read_timeout=60,
            request_checksum_calculation="when_required",
            s3={
                "addressing_style": "path" if endpoint else "auto",
                "use_accelerate_endpoint": False,
            },
        )
    except (TypeError, ValueError):
        _fail("s3_sdk_unsupported")
    client = None
    try:
        client = boto3.session.Session().client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            use_ssl=True,
            config=config,
        )
        client.meta.events.register_first(
            "before-send.s3", _guard_transport(endpoint, read_only=read_only)
        )
        fields = client.meta.service_model.operation_model("PutObject").input_shape.members
        if {"IfNoneMatch", "ChecksumSHA256"} <= fields.keys():
            return client
    except Exception:  # noqa: BLE001 - SDK and credential providers may include secrets in errors
        _close(client)
        _fail("s3_client_unavailable")
    _close(client)
    _fail("s3_sdk_unsupported")


def _close(client):
    if client is not None:
        with suppress(Exception):
            client.close()


def _status(response):
    if isinstance(response, dict):
        meta = response.get("ResponseMetadata")
        if isinstance(meta, dict):
            return meta.get("HTTPStatusCode")
    return None


def _matches(response, size, sha256):
    with closing(response["Body"]) as body:
        length = response.get("ContentLength")
        if (
            _status(response) != 200
            or type(length) is not int
            or "ContentRange" in response
            or response.get("DeleteMarker")
            or "Error" in response
        ):
            raise ValueError("invalid_readback")
        if length != size:
            return False
        digest = hashlib.sha256()
        remaining = size
        while True:
            chunk = body.read(min(READ_BLOCK, remaining + 1))
            if not isinstance(chunk, bytes):
                raise TypeError("invalid_body")
            if not chunk:
                return remaining == 0 and digest.hexdigest() == sha256
            if len(chunk) > remaining:
                return False
            digest.update(chunk)
            remaining -= len(chunk)


def _read(client, target, size, sha256, *, initial=False, existing=False):
    """Return False only on an explicit object-not-found response before writing."""
    reason = "s3_read_failed" if initial else "s3_readback_failed"
    try:
        response = client.get_object(**target)
    except Exception as exc:  # noqa: BLE001 - sanitize SDK exceptions at the adapter boundary
        reply = getattr(exc, "response", None)
        status = _status(reply)
        if initial and status == 404:
            error = reply.get("Error")
            if isinstance(error, dict) and error.get("Code") in ("NoSuchKey", "NotFound", "404"):
                return False
        if initial and status in (401, 403):
            _fail("s3_access_denied")
        _fail(reason)
    try:
        matches = _matches(response, size, sha256)
    except Exception:  # noqa: BLE001 - a streaming response can fail while reading or closing
        _fail(reason)
    if not matches:
        _fail("s3_object_conflict" if initial or existing else "s3_readback_mismatch")
    return True


def _put(client, target, stream, size, sha256):
    """Return True if another writer won the condition. Never retry a PUT."""
    try:
        response = client.put_object(
            **target,
            Body=stream,
            ContentLength=size,
            IfNoneMatch="*",
            ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode("ascii"),
        )
    except Exception as exc:  # noqa: BLE001 - an exception does not establish write failure
        status = _status(getattr(exc, "response", None))
        if status == 412:
            return True
        if status == 409:
            _fail("s3_write_conflict")
        if status in (401, 403):
            _fail("s3_access_denied")
        _fail("s3_write_unknown")
    if _status(response) != 200 or "Error" in response:
        _fail("s3_write_unknown")
    return False


def _source(entry, hashes):
    size, sha256 = entry.get("size"), hashes.get("sha256")
    if (
        type(size) is not int
        or size < 1
        or not isinstance(sha256, str)
        or not re.fullmatch("[0-9a-f]{64}", sha256)
    ):
        raise InputProblem("invalid_s3_source")
    return size, sha256


def upload(stream, entry, hashes, *, bucket, key, endpoint=None, region=None, client=None):
    """The caller holds the source lock and supplies a checked, rewound binary stream."""
    validate(bucket, key, endpoint, region)
    size, sha256 = _source(entry, hashes)
    if size > MAX_PUT_BYTES:
        _fail("s3_single_put_limit")
    try:
        offset = stream.tell()
    except (AttributeError, OSError, ValueError):
        _fail("invalid_s3_source")
    if offset != 0:
        _fail("invalid_s3_source")

    target = {"Bucket": bucket, "Key": key}
    owned = client is None
    if owned:
        client = _client(endpoint, region)
    try:
        existing = _read(client, target, size, sha256, initial=True)
        if not existing:
            existing = _put(client, target, stream, size, sha256)
            _read(client, target, size, sha256, existing=existing)
        return {"status": "verified", "bytes": size, "sha256": sha256, "existing": existing}
    finally:
        if owned:
            _close(client)
