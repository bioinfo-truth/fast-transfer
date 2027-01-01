"""Verified, non-replacing publication into an existing private Linux directory."""

from contextlib import contextmanager
import errno
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat

from .intake import InputProblem, safe_name
from .local_jobs import acquire
from .space import MARGIN, RESERVE, rounded


BLOCK = 4 * 1024**2


def _fail(reason):
    raise InputProblem(reason, "manual_review") from None


def _require(condition, reason):
    if not condition:
        _fail(reason)


@contextmanager
def _open_dir(path):
    # Follow no symlinks, including in ancestors. FDs anchor all subsequent writes.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            new = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new
        yield fd
    finally:
        os.close(fd)


def _mount_id(fd):
    # Device IDs alone cannot distinguish a bind mount or a replacement mount.
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as stream:
            for line in stream:
                if line.startswith(b"mnt_id:"):
                    return int(line.split(b":", 1)[1])
    except (OSError, ValueError):
        pass
    _fail("nas_mount_unverifiable")


def _identity(fd, mount):
    token = None
    if mount is not None:
        with _open_dir(mount) as point, _open_dir(mount.parent) as parent:
            mid = _mount_id(point)
            _require(mid != _mount_id(parent), "nas_mount_missing")
            _require(mid == _mount_id(fd), "nas_mount_mismatch")
            info = os.fstat(point)
            token = (mid, info.st_dev, info.st_ino)
    info = os.fstat(fd)
    _require(
        info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700,
        "unsafe_delivery_directory",
    )
    return info.st_dev, info.st_ino, token


def _compare(actual, expected):
    if actual[2] != expected[2]:
        _fail("nas_mount_changed")
    _require(actual == expected, "delivery_directory_changed")


@contextmanager
def _destination(directory, mount, identity=None):
    try:
        for path in (directory, mount) if mount is not None else (directory,):
            _require(
                isinstance(path, Path) and path.anchor == "/" and ".." not in path.parts
                and ".ft" not in path.parts and path != Path("/"),
                "unsafe_delivery_directory",
            )
        if mount is not None:
            _require(directory.is_relative_to(mount), "nas_mount_mismatch")
        with _open_dir(directory) as fd:
            current = _identity(fd, mount)
            if identity is not None:
                _compare(current, identity)
            _require(not os.fstatvfs(fd).f_flag & os.ST_RDONLY, "delivery_read_only")
            _require(acquire(fd), "delivery_directory_busy")
            yield fd, current
    except InputProblem as exc:
        _fail(exc.code)
    except OSError as exc:
        if exc.errno in (errno.EDQUOT, errno.ENOSPC):
            _fail("disk_budget_exceeded")
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            _fail("unsafe_delivery_directory")
        if exc.errno in (errno.ENOENT, errno.EACCES, errno.ESTALE):
            _fail("delivery_path_unavailable")
        _fail("delivery_io_failed")
    except (TypeError, ValueError, OverflowError):
        _fail("invalid_delivery_input")


def validate(directory: Path, *, mount: Path | None = None):
    """Check without creating anything. Pass the identity to every upload in a batch."""
    with _destination(directory, mount) as (_, identity):
        return identity


def _space(fd, remaining):
    info = os.fstatvfs(fd)
    _require(not info.f_flag & os.ST_RDONLY, "delivery_read_only")
    quantum = max(info.f_frsize, 1)
    _require(
        info.f_bavail * quantum >= RESERVE + MARGIN + rounded(remaining, quantum),
        "disk_budget_exceeded",
    )


def _stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _readback(fd, name, info, size, sha256, checkpoint, *, existing):
    """Read the target inode through a fresh descriptor before crediting its bytes."""
    reason = "delivery_file_conflict" if existing else "delivery_readback_mismatch"
    _require(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
        and info.st_size == size,
        reason,
    )
    digest = hashlib.sha256()
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        _require(_stamp(os.fstat(handle)) == _stamp(info), "delivery_file_changed")
        remaining = size
        while remaining:
            checkpoint()
            block = os.read(handle, min(BLOCK, remaining))
            _require(block, reason)
            digest.update(block)
            remaining -= len(block)
    finally:
        os.close(handle)
    _require(digest.hexdigest() == sha256, reason)
    checkpoint()
    _require(_stamp(_stat(fd, name)) == _stamp(info), "delivery_file_changed")


def _write(stream, handle, size, sha256, checkpoint):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = stream.read(min(BLOCK, remaining))
        _require(isinstance(block, bytes) and 0 < len(block) <= remaining, "source_size_mismatch")
        digest.update(block)
        view = memoryview(block)
        while view:
            checkpoint(remaining)
            count = os.write(handle, view)
            _require(count > 0, "delivery_io_failed")
            remaining -= count
            view = view[count:]
    _require(stream.read(1) == b"", "source_size_mismatch")
    _require(digest.hexdigest() == sha256, "source_checksum_mismatch")
    os.fsync(handle)
    return os.fstat(handle)


def _publish(stream, fd, name, size, sha256, checkpoint):
    checkpoint(size)
    temp = ".ft-copy-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
    handle = os.open(temp, flags, mode=0o600, dir_fd=fd)
    created = os.fstat(handle)
    try:
        try:
            complete = _write(stream, handle, size, sha256, checkpoint)
        finally:
            os.close(handle)
        _readback(fd, temp, complete, size, sha256, checkpoint, existing=False)
        checkpoint(0)
        _require(_stamp(_stat(fd, temp)) == _stamp(complete), "delivery_file_changed")
        try:
            os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            _fail("delivery_file_conflict")
        except OSError as exc:
            if exc.errno in (errno.EOPNOTSUPP, errno.EPERM, errno.EXDEV):
                _fail("delivery_publish_unsupported")
            raise
    finally:
        # Remove only our own temporary name, always via the original directory FD.
        _require(os.path.samestat(_stat(fd, temp), created), "delivery_file_changed")
        os.unlink(temp, dir_fd=fd)
    os.fsync(fd)
    checkpoint()
    final = _stat(fd, name)
    _require(
        os.path.samestat(final, complete) and final.st_size == size and final.st_nlink == 1
        and final.st_mtime_ns == complete.st_mtime_ns,
        "delivery_file_changed",
    )


def upload(stream, entry, hashes, *, directory, mount=None, identity=None):
    """Recheck existing results or verify a private copy and atomically link it into place."""
    with _destination(directory, mount, identity) as (fd, pinned):
        name = safe_name(entry.get("name"))
        size, sha256 = entry.get("size"), hashes.get("sha256")
        _require(type(size) is int and size > 0, "invalid_delivery_input")
        _require(
            isinstance(sha256, str) and re.fullmatch("[0-9a-f]{64}", sha256),
            "invalid_delivery_input",
        )

        def checkpoint(remaining=None):
            # Test the *visible* mount and directory. Never write through this new FD.
            with _open_dir(directory) as current:
                _compare(_identity(current, mount), pinned)
            if remaining is not None:
                _space(fd, remaining)

        try:
            info = _stat(fd, name)
        except FileNotFoundError:
            _publish(stream, fd, name, size, sha256, checkpoint)
            existing = False
        else:
            _readback(fd, name, info, size, sha256, checkpoint, existing=True)
            existing = True
    return dict(status="verified", existing=existing, sha256=sha256, bytes=size)
