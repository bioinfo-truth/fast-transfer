"""Issue a private, expiring GET URL for one existing, checksum-verified S3 object."""

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote, urlsplit

from . import local_s3
from .intake import InputProblem
from .safe_http import public_addresses

UTC = timezone.utc  # noqa: UP017 - Python 3.10 lacks datetime.UTC
DEFAULT_TTL = 86400
MAX_TTL = 7 * 86400
SIGNED_FIELDS = {
    "X-Amz-Algorithm",
    "X-Amz-Credential",
    "X-Amz-Date",
    "X-Amz-Expires",
    "X-Amz-SignedHeaders",
    "X-Amz-Signature",
    "X-Amz-Security-Token",
    "versionId",
}


def _fail(reason):
    raise InputProblem(reason, "manual_review") from None


def validate(bucket, key, endpoint=None, region=None, ttl=DEFAULT_TTL):
    """Offline syntax and scope checks. The real SDK path also checks DNS before access."""
    if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
        raise InputProblem("invalid_link_ttl")
    if not endpoint:
        raise InputProblem("link_endpoint_required")
    local_s3.validate(bucket, key, endpoint, region)
    host = urlsplit(endpoint).hostname
    if (
        "." not in host
        or not re.fullmatch(r"(?:[a-z]{2,63}|xn--[a-z0-9-]+)", host.rsplit(".", 1)[1])
        or host.endswith(
            (
                ".localhost",
                ".local",
                ".internal",
                ".lan",
                ".home",
                ".arpa",
                ".test",
                ".example",
                ".invalid",
                ".onion",
            )
        )
    ):
        raise InputProblem("invalid_link_endpoint")


def _verified_version(client, target, size, sha256):
    try:
        response = client.get_object(**target)
        matches = local_s3._matches(response, size, sha256)
        version = response.get("VersionId")
    except Exception:  # noqa: BLE001 - never disclose provider messages, account or object details
        _fail("link_object_unavailable")
    if not matches:
        _fail("link_object_mismatch")
    if version in (None, "null"):
        return None
    if not isinstance(version, str) or not version or not version.isprintable():
        _fail("link_object_unavailable")
    return version


def _expiration(url, endpoint, target, ttl):
    # Rely on the SDK for signing. Check the returned origin, exact object,
    # version and lifetime before handing this bearer URL to the private writer.
    if (
        not isinstance(url, str)
        or len(url) > 32768
        or not url.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 or c in "#\\" for c in url)
    ):
        raise ValueError("invalid_link")
    parsed = urlsplit(url)
    origin = urlsplit(endpoint)
    path = quote("/" + target["Bucket"] + "/" + target["Key"], safe="/")
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.path != path
        or parsed.netloc.lower() != origin.netloc.lower()
    ):
        raise ValueError("invalid_target")
    pairs = parse_qsl(
        parsed.query,
        strict_parsing=True,
        keep_blank_values=True,
        errors="strict",
        max_num_fields=len(SIGNED_FIELDS),
    )
    fields = dict(pairs)
    if (
        len(fields) != len(pairs)
        or fields.keys() - SIGNED_FIELDS
        or not all(fields.values())
        or fields.get("versionId") != target.get("VersionId")
        or fields["X-Amz-Algorithm"] != "AWS4-HMAC-SHA256"
        or fields["X-Amz-SignedHeaders"] != "host"
        or fields["X-Amz-Expires"] != str(ttl)
        or not fields["X-Amz-Credential"].endswith("/s3/aws4_request")
        or not re.fullmatch("[0-9a-f]{64}", fields["X-Amz-Signature"])
    ):
        raise ValueError("invalid_signing_parameters")
    issued = datetime.strptime(fields["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    expiry = issued + timedelta(seconds=ttl)
    if not issued <= datetime.now(UTC) < expiry:
        raise ValueError("invalid_signing_time")
    return expiry.isoformat(timespec="seconds").replace("+00:00", "Z")


def issue(entry, hashes, *, bucket, key, endpoint=None, region=None, ttl=DEFAULT_TTL, client=None):
    """Only the caller's dedicated private output file may receive the returned URL."""
    validate(bucket, key, endpoint, region, ttl)
    size, sha256 = local_s3._source(entry, hashes)
    target = {"Bucket": bucket, "Key": key}
    owned = client is None
    if owned:
        public_addresses(urlsplit(endpoint).hostname)
        client = local_s3._client(endpoint, region, read_only=True)
    try:
        version = _verified_version(client, target, size, sha256)
        if version is not None:
            target["VersionId"] = version
        try:
            url = client.generate_presigned_url(
                "get_object", Params=target, ExpiresIn=ttl, HttpMethod="GET"
            )
        except Exception:  # noqa: BLE001 - provider exceptions can contain a signed URL
            _fail("link_signing_failed")
        try:
            expires_at = _expiration(url, endpoint, target, ttl)
        except (KeyError, TypeError, ValueError, OverflowError):
            _fail("invalid_signed_link")
        return {
            "status": "issued",
            "url": url,
            "expires_at": expires_at,
            "version_bound": version is not None,
        }
    finally:
        if owned:
            local_s3._close(client)
