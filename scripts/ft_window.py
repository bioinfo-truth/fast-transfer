"""Bounded R2 windows. Only metadata and short-lived capabilities pass through the controller."""

import errno
import gzip
import stat
import http.client
import zlib
import os
import sys
import hashlib
import fcntl
import json
import time
import re
import shutil
import tempfile
import urllib.parse as P
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ft_public_worker import (
    ROOT,
    PIN,
    identity,
    validate,
    require,
    save,
    published,
    open_public,
    public_addresses,
    PinnedHTTPSConnection,
    InputProblem,
)

Mi = 1024**2


def room(d):
    return max(0, shutil.disk_usage(str(d)).free - 5 * 1024**3)


def disk_call(reason, action, *args, **kwargs):
    # Only local I/O can be classified here. A PUT exception is ambiguous.
    try:
        return action(*args, **kwargs)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise InputProblem(reason) from exc
        raise


def write_chunk(stream, data, directory, reason):
    require(len(data) <= room(directory), reason)
    written = disk_call(reason, stream.write, data)
    require(written == len(data), reason)


def strong(tag):
    return tag if tag and re.fullmatch(r'"[!#-~]{1,250}"', tag) else None


def endpoint(cap, key):
    u = P.urlsplit(cap)
    base, sep, tail = u.path.partition("/ft206-validation/")
    require(
        u.scheme == "https"
        and re.fullmatch(r"[a-f0-9]{32}\.r2\.cloudflarestorage\.com", u.netloc)
        and not u.fragment
        and sep
        and tail == key
        and hashlib.sha256(("https://" + u.netloc + base).encode()).hexdigest() == PIN,
        "destination",
    )
    return PinnedHTTPSConnection(
        u.hostname, public_addresses(u.hostname)[0], 180
    ), u.path + "?" + u.query


def probe(url, expected):
    name = validate(url)
    pub = published(url, name) if not expected else None
    r, c, _ = open_public(url, time.monotonic() + 30, max_redirects=3)
    try:
        require(
            r.getheader("Content-Encoding", "identity") == "identity"
            and "html" not in r.getheader("Content-Type", "").lower(),
            "not-file",
        )
        length = r.getheader("Content-Length", "")
        require(
            length.isdigit() or r.getheader("Transfer-Encoding", "").lower() == "chunked",
            "unknown-length",
        )
        size = int(length) if length else None
        require(size is None or size > 0, "empty")
        return dict(
            size=size,
            tag=strong(r.getheader("ETag")),
            expected=expected or pub,
            verification="provided" if expected else "publisher" if pub else "transport",
            space=room(tempfile.gettempdir()),
        )
    finally:
        r.close()
        c.close()


class SourceWindow:
    """Resume a short source response inside one PUT part, never a storage write."""

    def __init__(self, q):
        self.q = q
        self.offset = 0
        self.response = self.connection = None
        self.retries = 0

    def close(self):
        if self.response is not None:
            try:
                self.response.close()
            finally:
                self.connection.close()
                self.response = self.connection = None

    def connect(self):
        q = self.q
        m = q["meta"]
        start = q["pos"] + self.offset
        end = q["pos"] + q["length"] - 1
        ranged = bool(self.offset or m["size"] > q["length"])
        self.response, self.connection, _ = open_public(
            q["url"],
            time.monotonic() + 60,
            max_redirects=3,
            byte_range=(start, end) if ranged else None,
            if_match=m["tag"] if ranged else None,
        )
        r = self.response
        require(
            r.getheader("Content-Encoding", "identity") == "identity"
            and (not m["tag"] or r.getheader("ETag") == m["tag"]),
            "source-changed",
        )
        if ranged:
            require(
                r.getheader("Content-Range") == f"bytes {start}-{end}/{m['size']}", "wrong-range"
            )
        length = r.getheader("Content-Length")
        require(length is None or length == str(end - start + 1), "wrong-length")

    def read(self, count):
        while True:
            try:
                if self.response is None:
                    self.connect()
                chunk = self.response.read(count)
                if chunk or self.offset == self.q["length"]:
                    self.offset += len(chunk)
                    return chunk
                reason = "short-source"
            except (ConnectionError, TimeoutError, http.client.IncompleteRead):
                reason = "source-connection"
            self.close()
            # Only a strong validator can bind a second request to the exact
            # byte stream whose prefix has already entered the rolling hash.
            if (
                not self.offset
                or self.offset >= self.q["length"]
                or not strong(self.q["meta"]["tag"])
                or self.retries >= 3
            ):
                raise InputProblem(reason)
            self.retries += 1
            time.sleep(2**self.retries)


def send(q, key):
    pos = q["pos"]
    length = q["length"]
    m = q["meta"]
    size = m["size"]
    ranged = bool(size and size > length)
    require(not ranged or m["expected"] or m["tag"], "source-validator-required")
    scratch = tempfile.gettempdir()
    require(length <= room(scratch), "source-space")
    require(type(size) is int and 0 < length <= size - pos, "size")
    r = SourceWindow(q)
    try:
        sha = hashlib.sha256()
        parts = []
        sent = 0
        for i, part in enumerate(q["parts"], 1):
            count = min(q["step"], length - sent)
            md = hashlib.md5()
            with disk_call("source-space", tempfile.TemporaryFile, dir=scratch, buffering=0) as buf:
                while buf.tell() < count:
                    b = r.read(min(Mi, count - buf.tell()))
                    if not b:
                        break
                    if not pos and not sent and not buf.tell():
                        require(
                            not b.lstrip().lower().startswith((b"<html", b"<!doctype html")),
                            "not-file",
                        )
                    sha.update(b)
                    md.update(b)
                    write_chunk(buf, b, scratch, "source-space")
                actual = buf.tell()
                require(actual > 0 and count == actual, "short-source")
                tag = '"' + md.hexdigest() + '"'
                if part.get("done"):
                    require(tag == part["done"], "part-changed")
                else:
                    conn, path = endpoint(part["cap"], key)
                    try:
                        buf.seek(0)
                        conn.request(
                            "PUT",
                            path,
                            body=buf,
                            headers={"Content-Length": str(actual)},
                        )
                        ans = conn.getresponse()
                        require(
                            ans.status == 200 and ans.getheader("ETag") == tag,
                            "part-unconfirmed",
                        )
                    except (OSError, http.client.HTTPException) as exc:
                        # Bytes may have reached storage. Never classify this
                        # as an interrupted source read on the controller.
                        raise InputProblem("part-outcome-unknown") from exc
                    finally:
                        conn.close()
                parts.append(dict(PartNumber=i, ETag=tag))
                sent += actual
        require(sent == length and not r.read(1), "range-or-window")
        return dict(sha=sha.hexdigest(), length=sent, parts=parts)
    finally:
        r.close()


def checked_tail(path, state, pos, length, digest):
    """Re-read the last committed window before acknowledging a lost reply."""
    end = pos + length
    chunks = state.get("chunks")
    require(
        state["offset"] == end
        and state.get("last") == digest
        and chunks
        and chunks[-1] == [length, digest]
        and sum(size for size, _ in chunks) == end
        and path.is_file(),
        "lost-checkpoint",
    )
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        require(info.st_size == end and info.st_nlink == 1, "lost-checkpoint")
        stream.seek(pos)
        while stream.tell() < end:
            data = stream.read(min(Mi, end - stream.tell()))
            require(data, "short-recheck")
            sha.update(data)
    require(sha.hexdigest() == digest, "transport-hash")
    return digest


def sink(q, key, n):
    # Both directories must be provisioned on the intended delivery volume.
    # A missing mount must not silently redirect payloads to the system disk.
    incoming, deliveries = ROOT / "incoming", ROOT / "deliveries"
    require(
        all(not path.is_symlink() and path.is_dir() for path in (incoming, deliveries)),
        "receiver-layout",
    )
    require(incoming.stat().st_dev == deliveries.stat().st_dev, "receiver-filesystem")
    base = incoming / ("r2-" + n)
    require(not base.is_symlink(), "unsafe")
    base.mkdir(mode=0o700, exist_ok=True)
    require(not any(x.is_symlink() for x in base.iterdir()), "unsafe")
    f = base / "data.part"
    order = base / "windows.json"
    folder = deliveries / ("r2-" + n)
    dst = folder / validate(q["url"])
    require(not folder.is_symlink() and not dst.is_symlink(), "unsafe")
    with (base / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        m = q["meta"]
        op = q["op"]
        pos = q["pos"]
        d = (
            json.loads(order.read_bytes())
            if order.exists()
            else dict(url=q["url"], meta=m, offset=0)
        )
        if m["size"] is None and d["offset"]:
            m["size"] = d["offset"]
        require(d["url"] == q["url"] and d["meta"] == m, "order-changed")
        if op == "finish":
            require(m["size"] == pos == d["offset"] and pos > 0, "incomplete")
            src = dst if dst.exists() else f
            require(src.stat().st_size == pos, "size")
            h = hashlib.sha256()
            publisher_md5 = q.get("publisher_md5")
            md5 = hashlib.md5(usedforsecurity=False) if publisher_md5 is not None else None
            with src.open("rb") as inp:
                for length, want in d["chunks"]:
                    part = hashlib.sha256()
                    while length:
                        b = inp.read(min(Mi, length))
                        require(b, "short-recheck")
                        length -= len(b)
                        part.update(b)
                        h.update(b)
                        if md5 is not None:
                            md5.update(b)
                    require(part.hexdigest() == want, "transport-hash")
                require(inp.tell() == pos, "layout")
            sha = h.hexdigest()
            require(not m["expected"] or m["expected"] == sha, "hash-mismatch")

            receipt = dict(url=q["url"], sha256=sha, size=pos, verification=m["verification"])
            if md5 is not None:
                require(md5.hexdigest() == publisher_md5, "publisher-md5")
                receipt["md5"] = md5.hexdigest()
            if dst.suffix.lower() == ".gz":
                # Read every member, including its CRC and length trailer. Do
                # not materialize the decompressed payload on disk or in RAM.
                try:
                    with gzip.open(src, "rb") as compressed:
                        while compressed.read(Mi):
                            pass
                except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
                    raise InputProblem("gzip-integrity") from exc
                receipt["gzip_verified"] = True

            folder.mkdir(mode=0o700, exist_ok=True)
            if not dst.exists():
                f.chmod(0o600)
                os.link(str(f), str(dst))
            if f.exists() and f.samefile(dst):
                f.unlink()
            return receipt
        require(not dst.exists(), "destination-conflict")
        if op == "space":
            require(not f.exists() or order.exists(), "existing-part")
            reply = dict(space=room(base), offset=d["offset"], last=d.get("last"))
            if "checkpoint" in q and d["offset"] != pos:
                tail = q["checkpoint"]
                reply["verified_tail"] = checked_tail(f, d, pos, tail["length"], tail["sha"])
            return reply
        length = q["length"]
        end = pos + length
        if d["offset"] == end:
            checked_tail(f, d, pos, length, q["sha"])
            return dict(offset=end)
        require(
            pos == d["offset"] and (f.stat().st_size if f.exists() else 0) >= pos,
            "offset",
        )
        # A killed worker can leave an unverified suffix. Only the private
        # regular file bound to this checkpoint may be shortened.
        if f.exists():
            info = f.stat()
            require(
                order.exists() and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                "existing-part",
            )
            require(sum(size for size, _ in d.get("chunks", [])) == pos, "offset")
            if info.st_size > pos:
                with f.open("r+b", buffering=0) as out:
                    out.truncate(pos)
                    os.fsync(out.fileno())
        require(room(base) >= length, "receiver-space")
        disk_call("receiver-space", save, order, d)
        conn, path = endpoint(q["cap"], key)
        try:
            conn.request(
                "GET",
                path,
                headers={"If-Match": q["etag"], "Accept-Encoding": "identity"},
            )
            resp = conn.getresponse()
            require(
                resp.status == 200
                and resp.getheader("ETag") == q["etag"]
                and int(resp.getheader("Content-Length")) == length,
                "object-changed",
            )
            sha = hashlib.sha256()
            with disk_call(
                "receiver-space", f.open, "r+b" if f.exists() else "xb", buffering=0
            ) as out:
                out.seek(pos)
                try:
                    while out.tell() < end:
                        b = resp.read(min(Mi, end - out.tell()))
                        require(b, "short-r2")
                        write_chunk(out, b, base, "receiver-space")
                        sha.update(b)
                    disk_call("receiver-space", os.fsync, out.fileno())
                    require(sha.hexdigest() == q["sha"], "window-hash")
                except Exception:
                    # Once save() begins the rename may have committed. Keep
                    # rollback strictly before that boundary.
                    out.truncate(pos)
                    os.fsync(out.fileno())
                    raise
            d.update(offset=end, last=q["sha"])
            d.setdefault("chunks", []).append([length, q["sha"]])
            if m["size"] is None:
                d["meta"]["size"] = end
            save(order, d)
            return dict(offset=end)
        finally:
            conn.close()


def main(q):
    n = identity(q["url"])
    op = q["op"]
    pos = q.get("pos", 0)
    require(type(pos) == int and pos >= 0, "pos")
    key = "dynamic-" + n + "-" + str(pos) + ".bin"
    if os.environ.get("SSH_ORIGINAL_COMMAND") == "window":
        if op == "probe":
            return probe(q["url"], q["expected"])
        require(op == "send", "operation")
        return send(q, key)
    require(Path.cwd() == ROOT and op in ("sink", "space", "finish"), "role")
    return sink(q, key, n)


if __name__ == "__main__":
    import signal

    signal.alarm(4200)
    os.umask(0o077)
    try:
        print(json.dumps(main(json.loads(sys.stdin.buffer.read(65536)))))
    except Exception as e:
        print(json.dumps(dict(error=e.code if isinstance(e, InputProblem) else type(e).__name__)))
        sys.exit(1)
