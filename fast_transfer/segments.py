"""Bounded parallel HTTPS ranges with a durable, contiguous verified prefix."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import os
import re
import stat
import threading
import time

from . import download
from .intake import InputProblem
from .local_jobs import digest, private, read, require, save
from .safe_http import SourceHTTPStatus
from .space import BackendNeeds, SpaceGuard


class NoRanges(Exception):
    """The original URL can still be fetched and checked as one object."""


def marker(job, entry):
    return job.meta / ("range-" + entry["name"] + ".json")


def _strong(value):
    return isinstance(value, str) and re.fullmatch(r'"[!#-~]{1,1022}"', value)


def _note(job, entry):
    try:
        note = read(marker(job, entry))
    except (ValueError, RecursionError, OverflowError) as exc:
        if isinstance(exc, InputProblem):
            raise
        raise InputProblem("invalid_range_checkpoint", "manual_review") from None
    require(
        isinstance(note, dict)
        and note.get("job_id") == job.id
        and note.get("file") == entry["name"]
        and all(type(note.get(k)) is int for k in ("offset", "device", "inode"))
        and 0 <= note["offset"] <= entry["size"]
        and _strong(note.get("etag"))
        and all(
            isinstance(note.get(k), str) and re.fullmatch("[0-9a-f]{64}", note[k])
            for k in ("sha256", "source")
        ),
        "invalid_range_checkpoint",
    )
    return note


def _matches(note, info):
    private(info)
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink in (1, 2)
        and info.st_dev == note["device"]
        and info.st_ino == note["inode"],
        "local_stage_conflict",
    )


def recover(job, entry, *, keep=False):
    """Remove an owned stage, or keep a resumable file on a non-terminal stop."""
    path = job.parts / entry["name"]
    mark = marker(job, entry)
    if not os.path.lexists(mark):
        return False
    note = _note(job, entry)
    try:
        info = path.lstat()
    except FileNotFoundError:
        mark.unlink()
        return False
    _matches(note, info)
    if info.st_nlink == 2:
        target = job.root / entry["name"]
        require(os.path.samestat(info, target.lstat()), "local_stage_conflict")
    elif keep and not os.path.lexists(job.root / entry["name"]):
        return True
    path.unlink()
    mark.unlink()
    return False


def clear(job):
    for entry in job.entries:
        if os.path.lexists(marker(job, entry)):
            recover(job, entry)


def _block(url, deadline, start, end, total, validator, stop, *, probe=False):
    if stop.is_set():
        raise InputProblem("range_stopped", "manual_review")
    response = connection = None
    try:
        response, connection, _ = download.open_public(
            url, deadline, byte_range=(start, end), if_match=validator
        )
        if response.status != 206:
            raise InputProblem("invalid_range_response")
        headers = response.headers
        expected = end - start + 1
        if (
            headers.get_all("Content-Range", []) != [f"bytes {start}-{end}/{total}"]
            or headers.get_all("Content-Length", []) != [str(expected)]
            or headers.get_all("Transfer-Encoding", [])
            or headers.get_all("Content-Encoding", ["identity"]) != ["identity"]
        ):
            raise InputProblem("invalid_range_response")
        tags = headers.get_all("ETag", [])
        if not probe and (len(tags) != 1 or not _strong(tags[0])):
            if validator is None:
                raise NoRanges
            raise InputProblem("source_changed", "manual_review")
        if validator is not None and tags != [validator]:
            raise InputProblem("source_changed", "manual_review")
        buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stop.is_set():
                raise InputProblem("download_deadline", "manual_review")
            if connection.sock:
                connection.sock.settimeout(min(30, remaining))
            data = response.read1(min(1024**2, expected + 1 - len(buf)))
            if not data:
                break
            buf.extend(data)
            if len(buf) > expected:
                raise InputProblem("source_size_exceeded")
        if len(buf) != expected:
            raise InputProblem("source_size_mismatch")
        return buf, (tags[0] if tags else None)
    finally:
        if response is not None:
            response.close()
        if connection is not None:
            connection.close()


def sample(url, size, deadline):
    start = time.monotonic()
    n = min(size, 65536)
    _block(url, deadline, 0, n - 1, size, None, threading.Event(), probe=True)
    return n, max(time.monotonic() - start, 0.001)


def _restore(stream, note, md5, sha, progress):
    info = os.fstat(stream.fileno())
    _matches(note, info)
    require(info.st_nlink == 1 and info.st_size >= note["offset"], "local_partial_changed")
    left = note["offset"]
    while left:
        data = stream.read(min(left, 1024**2))
        require(data, "local_partial_changed")
        left -= len(data)
        md5.update(data)
        sha.update(data)
        progress(note["offset"] - left, restoring=True)
    end = os.fstat(stream.fileno())
    require(
        sha.hexdigest() == note["sha256"] and end.st_ctime_ns == info.st_ctime_ns,
        "local_partial_changed",
    )
    # A crash between data fsync and marker replacement may leave unconfirmed bytes.
    stream.truncate(note["offset"])


def _parallel(url, deadline, start, total, chunk, count, tag, stop, tick):
    # Futures may finish in any order. Commit only the contiguous prefix.
    with ThreadPoolExecutor(max_workers=count, thread_name_prefix="ft-range") as pool:
        pending = deque()
        try:
            while pending or start < total:
                while len(pending) < count and start < total:
                    end = min(total, start + chunk)
                    pending.append(
                        pool.submit(_block, url, deadline, start, end - 1, total, tag, stop)
                    )
                    start = end
                first = pending.popleft()
                while not first.done():
                    wait([first], timeout=0.25)
                    tick()
                yield first.result()[0]
        finally:
            stop.set()
            for item in pending:
                item.cancel()


def transfer(job, entry, url, deadline, progress, *, chunk, connections):
    """Consume ranges of one immutable representation, resuming after rehash."""
    from contextlib import closing

    stage, mark = job.parts / entry["name"], marker(job, entry)
    size = entry["size"]
    source = digest(url)
    guard = SpaceGuard({stage.name: size}, job.parts, BackendNeeds.source_only())
    guard.check("download")
    stop = threading.Event()
    sha, md5 = hashlib.sha256(), hashlib.md5()
    note = _note(job, entry) if os.path.lexists(mark) else None
    if note and note["source"] != source:
        recover(job, entry)
        note = None
    if note:
        fd = os.open(stage, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        first = None
    else:
        try:
            first, tag = _block(url, deadline, 0, min(chunk, size) - 1, size, None, stop)
        except SourceHTTPStatus as exc:
            if exc.http_status in (200, 416):
                raise NoRanges from None
            raise
        fd = os.open(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        info = os.fstat(fd)
        note = dict(
            job_id=job.id,
            file=entry["name"],
            device=info.st_dev,
            inode=info.st_ino,
            source=source,
            etag=tag,
            offset=0,
            sha256=sha.hexdigest(),
        )

    with os.fdopen(fd, "r+b") as stream:
        if first is None:
            _restore(stream, note, md5, sha, progress)
        else:
            try:
                save(mark, note)
            except BaseException:
                if os.path.samestat(os.fstat(fd), stage.lstat()):
                    stage.unlink()
                raise
        resumed = note["offset"]

        def commit(data):
            guard.check("download", growth={"source": len(data)})
            if time.monotonic() >= deadline:
                raise InputProblem("download_deadline", "manual_review")
            stream.write(data)
            stream.flush()
            os.fsync(fd)
            md5.update(data)
            sha.update(data)
            note.update(offset=stream.tell(), sha256=sha.hexdigest())
            save(mark, note)
            progress(note["offset"], force=True)

        if first is not None:
            commit(first)
            del first
        with closing(
            _parallel(
                url,
                deadline,
                note["offset"],
                size,
                chunk,
                connections,
                note["etag"],
                stop,
                lambda: progress(note["offset"]),
            )
        ) as blocks:
            for data in blocks:
                commit(data)
        info = os.fstat(fd)
        _matches(note, stage.lstat())
        require(
            info.st_nlink == 1 and info.st_size == size and stream.tell() == size,
            "source_size_mismatch",
        )
        hashes = dict(md5=md5.hexdigest(), sha256=sha.hexdigest())
        require(
            all(not entry.get(k) or entry[k].lower() == v for k, v in hashes.items()),
            "source_checksum_mismatch",
        )
        guard.check("download")
        return dict(**hashes, bytes=size, resumed_bytes=resumed)
