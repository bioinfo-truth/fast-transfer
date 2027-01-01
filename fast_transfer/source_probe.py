"""Optional credential-free HEAD evidence for direct local HTTPS sources."""

import base64
import binascii
import http.client
import re
import time
from urllib.parse import urljoin

from .intake import InputProblem, public_url
from . import safe_http


def _single(headers, name):
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise InputProblem("ambiguous_head_metadata", "manual_review")
    return values[0].strip() if values else None


def _checksum(value):
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise InputProblem("invalid_head_checksum", "manual_review") from None
    if len(decoded) != 32 or base64.b64encode(decoded).decode("ascii") != value:
        raise InputProblem("invalid_head_checksum", "manual_review")
    return decoded.hex()


def evidence(headers):
    if headers.get_all("Transfer-Encoding") or headers.get_all("Content-Range"):
        raise InputProblem("ambiguous_head_metadata", "manual_review")
    if (_single(headers, "Content-Encoding") or "identity").lower() != "identity":
        raise InputProblem("unexpected_content_encoding", "manual_review")
    data = {}
    length = _single(headers, "Content-Length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,19}", length) or not 0 < int(length) < 2**63:
            raise InputProblem("invalid_content_length", "manual_review")
        data["size"] = int(length)

    # HEAD has no message content. Only a representation digest can describe
    # the complete file here (RFC 9530 Appendix B.2). ETags are validators.
    value = _single(headers, "Repr-Digest")
    if value is not None:
        names = set()
        for part in value.split(","):
            token = re.fullmatch(
                r"([a-z][a-z0-9_.-]*)[ \t]*=[ \t]*:([a-zA-Z0-9+/]+={0,2}):", part.strip()
            )
            if not token or token[1] in names:
                raise InputProblem("invalid_head_checksum", "manual_review")
            names.add(token[1])
            if token[1] == "sha-256":
                data["sha256"] = _checksum(token[2])

    # Multipart composite digests cannot be compared to a whole-file hash.
    if _single(headers, "x-amz-checksum-type") == "FULL_OBJECT":
        value = _single(headers, "x-amz-checksum-sha256")
        if value is not None:
            sha = _checksum(value)
            if data.get("sha256", sha) != sha:
                raise InputProblem("head_metadata_conflict", "manual_review")
            data["sha256"] = sha
    return data


def probe(url, *, timeout=30):
    """Do not read a response body, inherit proxy credentials or retry with GET."""
    deadline = time.monotonic() + timeout
    seen = set()
    for hop in range(4):
        parsed = public_url(url)
        if url in seen:
            raise InputProblem("redirect_loop")
        seen.add(url)
        addresses = safe_http.public_addresses(parsed.hostname)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InputProblem("download_deadline", "manual_review")
        connection = safe_http.PinnedHTTPSConnection(
            parsed.hostname, addresses[0], min(15, remaining)
        )
        response = None
        try:
            connection.request(
                "HEAD",
                parsed.path or "/",
                headers={
                    "User-Agent": "fast-transfer",
                    "Accept-Encoding": "identity",
                    "Want-Repr-Digest": "sha-256=10",
                },
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = _single(response.headers, "Location")
                if not location:
                    raise InputProblem("redirect_location_missing")
                if (
                    len(location) > 2048
                    or "\\" in location
                    or any(not 33 <= ord(c) < 127 for c in location)
                ):
                    raise InputProblem("invalid_redirect_location")
                if hop == 3:
                    raise InputProblem("too_many_redirects")
                url = urljoin(url, location)
                public_url(url)
                continue
            if response.status in (401, 403):
                raise InputProblem("source_access_denied", "manual_review")
            if response.status in (405, 501):
                raise InputProblem("head_not_supported", "manual_review")
            if response.status != 200:
                raise safe_http.SourceHTTPStatus(response)
            return evidence(response.headers)
        except (OSError, http.client.HTTPException):
            raise InputProblem("head_probe_failed", "manual_review") from None
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                connection.close()
    raise InputProblem("too_many_redirects")


def complete(url, details):
    """Check supplied expectations first. Never silently replace a supplied checksum."""
    for key, width in (("sha256", 64), ("md5", 32)):
        if key in details and not re.fullmatch(r"[0-9a-fA-F]{%d}" % width, details[key]):
            raise InputProblem("invalid_" + key)
    if not 0 < details.get("size", 1) < 2**63:
        raise InputProblem("invalid_size")
    found = probe(url)
    for key in details.keys() & found.keys():
        if str(details[key]).lower() != str(found[key]):
            raise InputProblem("head_metadata_conflict", "manual_review")
    if "size" in found:
        details.setdefault("size", found["size"])
    if "sha256" in found and not (details.get("sha256") or details.get("md5")):
        details["sha256"] = found["sha256"]
        return "https_head"
    return "provided"
