"""Isolated public URL worker. Inputs arrive on stdin. Never accept a destination path."""

import os
import sys
import hashlib
import json
import re
import time
import shutil
import urllib.parse as P
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fast_transfer.safe_http import (
    open_public,
    public_url,
    public_addresses,
    PinnedHTTPSConnection,
    InputProblem,
)

ROOT = Path(os.environ.get("FT_DELIVERY_ROOT", str(Path.home() / "fast-transfer")))
PIN = os.environ.get("FT_STORAGE_PIN", "")


def require(ok, code):
    if not ok:
        raise InputProblem(code)


def windows_digest(rows, size, *, controller=False):
    """Bind the ordered lengths and SHA-256s without sending an unbounded journal."""
    require(type(rows) is list and rows and type(size) is int and size > 0, "lost-checkpoint")
    digest = hashlib.sha256()
    offset = 0
    for row in rows:
        require(type(row) is list and len(row) == (4 if controller else 2), "lost-checkpoint")
        if controller:
            start, length, sha, parts = row
            require(
                type(start) is int and start == offset and type(parts) is int and parts > 0,
                "lost-checkpoint",
            )
        else:
            length, sha = row
        require(
            type(length) is int
            and length > 0
            and type(sha) is str
            and re.fullmatch("[0-9a-f]{64}", sha),
            "lost-checkpoint",
        )
        digest.update(f"{length}:{sha}\n".encode("ascii"))
        offset += length
    require(offset == size, "lost-checkpoint")
    return digest.hexdigest()


def validate(url):
    u = public_url(url)
    name = u.path.split("/")[-1]
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", name) and not name.endswith("."),
        "filename",
    )
    require(
        not re.search(r"(?i)(?:token|signature|password|access.key|secret)[=:]|%0[ad]", u.path),
        "private-url",
    )
    require(not re.search(r"(?i)\.(html?|aspx?|php)$", name), "not-file")
    return name


def identity(url):
    validate(url)
    return hashlib.sha256(url.encode()).hexdigest()[:32]


def sync_directory(path):
    directory = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def save(path, data):
    require(not path.is_symlink(), "unsafe")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, allow_nan=False, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def digest(f):
    h = hashlib.sha256()
    with f.open("rb") as inp:
        for data in iter(lambda: inp.read(1024**2), b""):
            h.update(data)
    return h.hexdigest()


def checksum(text, name, individual):
    hits = set()
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?(?:\./)?(.+)", line.strip())
        if m and m[2] == name:
            hits.add(m[1].lower())
        if individual and re.fullmatch(r"[a-fA-F0-9]{64}", line.strip()):
            hits.add(line.strip().lower())
    require(len(hits) <= 1, "conflicting-checksums")
    return next(iter(hits), None)


def published(url, name):
    base = url.rsplit("/", 1)[0] + "/"
    end = time.monotonic() + 9
    candidates = [name + ".sha256", "SHA256SUMS", "sha256sums.txt", "SHASUMS256.txt"]
    for candidate in candidates:
        if time.monotonic() >= end:
            break
        try:
            r, c, _ = open_public(base + candidate, end, max_redirects=0)
            try:
                raw = r.read(524289)
                if len(raw) > 524288:
                    continue
            finally:
                r.close()
                c.close()
        except (OSError, InputProblem):
            continue
        value = checksum(raw.decode("ascii", "replace"), name, candidate == name + ".sha256")
        if value:
            return value


def headers(r):
    require(r.getheader("Content-Encoding", "identity") == "identity", "encoding")
    kind = r.getheader("Content-Type", "").lower().split(";")[0].strip()
    require(kind not in ("text/html", "application/xhtml+xml"), "not-file")
    raw = r.getheader("Content-Length", "")
    if not raw and r.getheader("Transfer-Encoding", "").lower() == "chunked":
        return 0
    require(raw.isdigit() and 0 < int(raw), "length")
    return int(raw)


CHUNK = 64 * 1024**2


def read_source(url, d, expected, allow_slow):
    p = d / "data.part"
    meta = d / "source.json"
    m = json.loads(meta.read_bytes()) if meta.exists() else {}
    n = p.stat().st_size if p.exists() else 0
    require(not n or m, "orphan")
    if m:
        require(
            m["url"] == url
            and (not expected or not m.get("expected") or m["expected"] == expected),
            "binding",
        )
        expected = expected or m.get("expected")
    size = m.get("size", 0)
    tag = m.get("tag")
    require(not size or n <= size, "overrun")
    if n and n == size:
        value = digest(p)
        require(not expected or value == expected, "hash-mismatch")
        return size, value, expected
    if not (size and (tag or expected) and m.get("ranges", True)):
        n = 0
    h = hashlib.sha256()
    if n:
        with p.open("rb") as prev:
            for b in iter(lambda: prev.read(1024**2), b""):
                h.update(b)
    start = time.monotonic()
    while True:
        end = min(n + CHUNK, size) if n else None
        try:
            r, c, _ = open_public(
                url,
                time.monotonic() + 30,
                max_redirects=3,
                byte_range=(n, end - 1) if n else None,
                if_match=tag if n else None,
            )
        except InputProblem as e:
            if e.code == "dns_lookup_failed" and not n:
                raise InputProblem("network-unavailable")
            raise
        except OSError as e:
            import ssl

            if isinstance(e, ssl.SSLError):
                raise InputProblem("tls-failure")
            if n:
                raise
            raise InputProblem("network-unavailable")
        try:
            length = headers(r)
            fresh = r.getheader("ETag", "")
            if not re.fullmatch(r'"[!#-~]{1,250}"', fresh):
                fresh = None
            require(not tag or tag == fresh, "source-changed")
            if n:
                require(
                    length == end - n
                    and r.getheader("Content-Range") == "bytes %d-%d/%d" % (n, end - 1, size),
                    "range",
                )
            else:
                require(not size or size == length, "source-changed")
                size = length
                tag = fresh
                ranges = bool(
                    size
                    and (tag or expected)
                    and r.getheader("Accept-Ranges", "").lower() == "bytes"
                )
                end = min(size, CHUNK) if ranges else size
                save(
                    meta,
                    dict(url=url, tag=tag, size=size, expected=expected, ranges=ranges),
                )
            require(shutil.disk_usage(str(d)).free > size - n + 5 * 1024**3, "space")
            with p.open("ab" if n else "wb") as out:
                while not size or n < end:
                    try:
                        b = r.read(min(1024**2 if n else 262144, end - n if size else 1024**2))
                    except (TimeoutError, ConnectionError):
                        if not n:
                            raise InputProblem("network-unavailable")
                        raise
                    if not b and not size:
                        break
                    require(b, "short-read")
                    if not size:
                        require(
                            shutil.disk_usage(str(d)).free > len(b) + 5 * 1024**3,
                            "space",
                        )
                    if not n:
                        require(
                            not b[:512].lstrip().lower().startswith((b"<!doctype html", b"<html")),
                            "not-file",
                        )
                        if not allow_slow and size >= 16 * 1024**2 and time.monotonic() - start > 5:
                            raise InputProblem("slow-link")
                    out.write(b)
                    h.update(b)
                    n += len(b)
                out.flush()
                os.fsync(out.fileno())
            if not size or n == size:
                require(n and not r.read(1), "framing")
                break
        finally:
            r.close()
            c.close()
    value = h.hexdigest()
    require(not expected or value == expected, "hash-mismatch")
    return n, value, expected


def put(cap, n, p, size):
    u = P.urlsplit(cap)
    require(
        u.scheme == "https"
        and re.fullmatch(r"[a-f0-9]{32}\.r2\.cloudflarestorage\.com", u.netloc)
        and not u.fragment,
        "capability",
    )
    base, sep, tail = u.path.partition("/ft206-validation/")
    require(
        sep
        and tail == n + ".bin"
        and hashlib.sha256(("https://" + u.netloc + base).encode()).hexdigest() == PIN,
        "destination",
    )
    conn = PinnedHTTPSConnection(u.hostname, public_addresses(u.hostname)[0], 180)
    try:
        with p.open("rb") as f:
            conn.request(
                "PUT",
                u.path + "?" + u.query,
                body=f,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    "If-None-Match": "*",
                },
            )
        r = conn.getresponse()
        require(r.status == 200, "put-unknown")
        return r.getheader("ETag")
    finally:
        conn.close()
