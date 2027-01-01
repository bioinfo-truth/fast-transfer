"""Stream one reviewed file to a private Linux directory over a single SSH session."""

import hashlib
import inspect
import json
import os
import re
import select
import shlex
import subprocess

from .intake import InputProblem, safe_name


SSH = (
    "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no", "-o", "ControlPath=none", "-o", "PermitLocalCommand=no",
    "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
)
IDLE_SECONDS = 1800


def _relative(directory):
    return (isinstance(directory, str) and 0 < len(directory) <= 2048
            and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,179}", part)
                    and not part.endswith(".") for part in directory.split("/")))


def validate(host, directory):
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", host):
        raise InputProblem("ssh_invalid_host")
    if not _relative(directory):
        raise InputProblem("ssh_invalid_directory")


def _receiver():
    """Sent as fixed Python source. Only stdin carries destination metadata and file bytes."""
    import hashlib
    import json
    import os
    import secrets
    import stat
    import sys

    def require(condition, code=11):
        if not condition:
            raise SystemExit(code)

    def destination(path, *, create=False):
        home = os.path.expanduser("~")
        require(os.path.isabs(home))
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(home, flags)
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o022)
        for part in path.split("/"):
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, flags, dir_fd=fd)
            except (NotADirectoryError, PermissionError):
                raise SystemExit(11)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        return fd

    def check_directory():
        # A pinned directory descriptor protects writes from symlink swaps.
        # Also ensure that the requested path still points at that directory.
        current = destination(directory)
        try:
            require(os.path.samestat(os.fstat(current), os.fstat(root)))
        finally:
            os.close(current)

    def info(filename):
        return os.stat(filename, dir_fd=root, follow_symlinks=False)

    def verified_file():
        try:
            before = info(name)
        except FileNotFoundError:
            return None
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid()
                and not before.st_mode & 0o077 and before.st_nlink == 1)
        require(before.st_size == size, 12)
        digest = hashlib.sha256()
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        with os.fdopen(fd, "rb") as stream:
            require(os.path.samestat(before, os.fstat(fd)))
            remaining = size
            while remaining:
                chunk = stream.read(min(1024**2, remaining))
                require(chunk, 12)
                digest.update(chunk)
                remaining -= len(chunk)
        after = info(name)
        require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)
        require(digest.hexdigest() == expected, 12)
        check_directory()
        return digest.hexdigest()

    source = sys.stdin.buffer
    os.umask(0o077)
    require(sys.platform == "linux" and sys.version_info >= (3, 10), 10)
    directory, name, size, expected = json.loads(source.readline(4096))
    require(_relative(directory) and _relative(name) and "/" not in name)
    require(type(size) is int and size > 0 and re.fullmatch("[0-9a-f]{64}", expected))
    root = destination(directory, create=True)
    existing = verified_file()
    if existing is not None:
        print("EXISTS", existing, flush=True)
        return

    stage = ".ft-incoming-" + secrets.token_hex(16)
    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=root)
    initial = os.fstat(fd)
    published = False
    try:
        try:
            with os.fdopen(fd, "wb") as out:
                print("READY", flush=True)
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    chunk = source.read(min(remaining, 1024**2))
                    require(chunk, 13)
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                require(source.read(7) == b"COMMIT\n" and not source.read(1), 13)
                require(digest.hexdigest() == expected, 13)
                out.flush()
                os.fsync(fd)
            check_directory()
            require(os.path.samestat(initial, info(stage)))
            try:
                os.link(stage, name, src_dir_fd=root, dst_dir_fd=root, follow_symlinks=False)
            except FileExistsError:
                print("CONFLICT", flush=True)
                raise SystemExit(12)
            published = True
        finally:
            # Only clean up this attempt's private staging inode, never the final name.
            if os.path.samestat(initial, info(stage)):
                os.unlink(stage, dir_fd=root)
        os.fsync(root)
        require(os.path.samestat(initial, info(name)))
        final = verified_file()
        require(final is not None, 14)
        print("VERIFIED", final, flush=True)
    except (OSError, SystemExit):
        if published:
            raise SystemExit(14)
        raise


def _send(pipe, data):
    data = memoryview(data)
    while data:
        if not select.select([], [pipe], [], IDLE_SECONDS)[1]:
            raise TimeoutError
        data = data[os.write(pipe.fileno(), data):]


def _reply(pipe):
    reply = bytearray()
    while len(reply) < 128:
        if not select.select([pipe], [], [], IDLE_SECONDS)[0]:
            raise TimeoutError
        data = os.read(pipe.fileno(), 128 - len(reply))
        if not data:
            return bytes(reply)
        reply.extend(data)
        if b"\n" in reply:
            return bytes(reply)
    raise ValueError


def _stream(pipe, stream, size, expected):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, 1024**2))
        if not isinstance(chunk, bytes) or not chunk or len(chunk) > remaining:
            raise InputProblem("ssh_source_changed", "manual_review")
        digest.update(chunk)
        _send(pipe, chunk)
        remaining -= len(chunk)
    if stream.read(1) != b"" or digest.hexdigest() != expected:
        raise InputProblem("ssh_source_changed", "manual_review")


def upload(stream, entry, hashes, *, host, directory):
    """The caller owns the locked, checked file. Never rewind or replay it here."""
    validate(host, directory)
    name = safe_name(entry.get("name"))
    size = entry.get("size")
    digest = hashes.get("sha256")
    if (type(size) is not int or size <= 0 or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise InputProblem("ssh_invalid_file")
    try:
        position = stream.tell()
    except (AttributeError, OSError, ValueError):
        raise InputProblem("ssh_invalid_file") from None
    if position != 0:
        raise InputProblem("ssh_invalid_file")

    source = "import re\n" + inspect.getsource(_relative) + inspect.getsource(_receiver) + "\n_receiver()"
    command = shlex.join(["python3", "-ISB", "-c", source])
    header = json.dumps([directory, name, size, digest]).encode() + b"\n"
    try:
        proc = subprocess.Popen(
            [*SSH, "--", host, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )
    except OSError:
        raise InputProblem("ssh_unavailable", "manual_review") from None
    committing = False
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        _send(proc.stdin, header)
        reply = _reply(proc.stdout)
        existing = reply != b"READY\n"
        if not existing:
            _stream(proc.stdin, stream, size, digest)
            # Once this marker may have reached the peer, silence is ambiguous.
            committing = True
            _send(proc.stdin, b"COMMIT\n")
            proc.stdin.close()
            reply = _reply(proc.stdout)
        else:
            proc.stdin.close()
        status = proc.wait(timeout=15)
        if committing and status == 12 and reply == b"CONFLICT\n":
            raise InputProblem("ssh_file_conflict", "manual_review")
        if not committing and status:
            reason = {10: "ssh_python_required", 11: "ssh_target_unsafe",
                      12: "ssh_file_conflict", 127: "ssh_python_required"}
            raise InputProblem(reason.get(status, "ssh_transfer_failed"), "manual_review")
        expected = (b"EXISTS " if existing else b"VERIFIED ") + digest.encode() + b"\n"
        if (status or reply != expected or not select.select([proc.stdout], [], [], 1)[0]
                or os.read(proc.stdout.fileno(), 1)):
            raise ValueError
        return dict(status="verified", sha256=digest, bytes=size, existing=existing)
    except InputProblem:
        raise
    except KeyboardInterrupt:
        if committing:
            raise InputProblem("ssh_publish_unknown", "manual_review") from None
        raise
    except (OSError, ValueError, subprocess.TimeoutExpired):
        reason = "ssh_publish_unknown" if committing else "ssh_transfer_failed"
        raise InputProblem(reason, "manual_review") from None
    finally:
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
