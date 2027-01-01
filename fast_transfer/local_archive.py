"""Optional, offline conversion of a verified local archive using an existing tool."""

import ctypes
import errno
import gzip
import hashlib
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zlib

from .intake import InputProblem
from .space import MARGIN, RESERVE


BLOCK = 1024**2


def _fail(reason):
    raise InputProblem(reason, "manual_review") from None


def detect():
    """Only locate an installed executable. Do not invoke a version check or installer."""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder):
            continue
        try:
            tool = (Path(folder) / "fasterq-dump").resolve(strict=True)
            info = tool.stat()
            if not stat.S_ISREG(info.st_mode) or not os.access(tool, os.X_OK):
                continue
            if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                _fail("unsafe_sra_toolkit")
            return tool
        except (OSError, RuntimeError):
            continue
    _fail("sra_toolkit_required")


def _deny_network():
    """Kernel-level denial inherited across exec, even if the tool ignores its config."""
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise OSError
    try:
        deny = 0x00050000 | errno.EPERM
        for name in (
            "socket", "socketpair", "connect", "bind", "listen", "accept", "accept4",
            "sendto", "sendmsg", "sendmmsg", "recvfrom", "recvmsg", "recvmmsg",
            "io_uring_setup",
        ):
            nr = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            if nr < 0 or lib.seccomp_rule_add(ctx, deny, nr, 0) != 0:
                raise OSError
        if lib.seccomp_load(ctx) != 0:
            raise OSError
    finally:
        lib.seccomp_release(ctx)


def _exec(limit, argv):
    """Run in a new isolated Python process, never in the client's interpreter."""
    try:
        _deny_network()
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    except (OSError, ValueError, AttributeError, OverflowError):
        sys.exit(125)
    try:
        os.execv(argv[0], argv)
    except OSError:
        sys.exit(126)


def _check_time(deadline):
    if time.monotonic() >= deadline:
        _fail("sra_conversion_timeout")


def _space(directory, remaining):
    if shutil.disk_usage(directory).free < RESERVE + MARGIN + remaining:
        _fail("disk_budget_exceeded")


def _check_workspace(directory, limit, deadline):
    used = 0
    for root, _, files in os.walk(directory):
        _check_time(deadline)
        for name in files:
            try:
                info = (Path(root) / name).lstat()
            except FileNotFoundError:
                continue  # Temporary tool files can disappear between scandir and stat.
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                _fail("unsafe_conversion_output")
            used += info.st_size
            if used > limit:
                _fail("sra_output_limit_exceeded")
    _space(directory, limit - used)


def _run(tool, archive, raw, scratch, layout, limit, deadline):
    if getattr(sys, "frozen", False) or not sys.executable:
        _fail("sra_isolation_runtime_required")
    # A frozen launcher is not a general-purpose interpreter. A Python zipapp can
    # import this module from its own absolute path without a source checkout.
    program = (
        "import sys;sys.path.insert(0,sys.argv[1]);"
        "from fast_transfer.local_archive import _exec;"
        "_exec(int(sys.argv[2]),sys.argv[3:])"
    )
    args = [
        sys.executable, "-ISB", "-c", program, str(Path(__file__).absolute().parents[1]),
        str(limit), str(tool), str(archive), "--outdir", str(raw), "--temp", str(scratch),
    ]
    if layout == "PAIRED":
        args.append("--split-files")
    env = dict(PATH="/usr/bin:/bin", HOME=str(scratch), TMPDIR=str(scratch), LANG="C.UTF-8")
    with subprocess.Popen(
        args, cwd=scratch, env=env, umask=0o077, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            while proc.poll() is None:
                _check_workspace(raw.parent, limit, deadline)
                try:
                    proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
    _check_workspace(raw.parent, limit, deadline)
    if proc.returncode == 125:
        _fail("sra_network_isolation_unavailable")
    if proc.returncode == 126:
        _fail("sra_toolkit_required")
    if proc.returncode == -signal.SIGXFSZ:
        _fail("sra_output_limit_exceeded")
    if proc.returncode:
        _fail("sra_conversion_failed")


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
        _fail("invalid_conversion_file")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def _hashes(path, deadline):
    before = _regular(path)
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        while block := stream.read(BLOCK):
            _check_time(deadline)
            sha.update(block)
            md5.update(block)
    if _regular(path) != before:
        _fail("conversion_file_changed")
    return dict(name=path.name, size=before[-1], sha256=sha.hexdigest(), md5=md5.hexdigest())


def _compress(source, target, remaining, deadline):
    stamp = _regular(source)
    expected = hashlib.sha256()
    with source.open("rb") as src, target.open("xb") as dst:
        os.fchmod(dst.fileno(), 0o600)
        with gzip.GzipFile(filename="", mode="wb", fileobj=dst, mtime=0) as gz:
            while block := src.read(BLOCK):
                _check_time(deadline)
                _space(target.parent, remaining - dst.tell())
                expected.update(block)
                gz.write(block)
                if dst.tell() > remaining:
                    _fail("sra_output_limit_exceeded")
        if dst.tell() > remaining:
            _fail("sra_output_limit_exceeded")
        dst.flush()
        os.fsync(dst.fileno())
    if stamp != _regular(source):
        _fail("conversion_file_changed")
    # Read through the trailer to verify both gzip integrity and the original content.
    readback, count = hashlib.sha256(), 0
    try:
        with gzip.open(target, "rb") as gz:
            while block := gz.read(BLOCK):
                _check_time(deadline)
                count += len(block)
                if count > stamp[-1]:
                    _fail("gzip_verification_failed")
                readback.update(block)
    except (gzip.BadGzipFile, EOFError, zlib.error):
        _fail("gzip_verification_failed")
    if count != stamp[-1] or expected.digest() != readback.digest():
        _fail("gzip_verification_failed")
    return dict(
        **_hashes(target, deadline), origin="local_conversion", gzip_verified=True,
        uncompressed_bytes=count, uncompressed_sha256=readback.hexdigest(),
    )


def _publish(staged, output):
    # Plain rename can replace a concurrently created empty directory.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        _fail("conversion_publish_unsupported")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(staged), -100, os.fsencode(output), 1):  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            _fail("output_exists")
        if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            _fail("conversion_publish_unsupported")
        _fail("conversion_publish_failed")


def convert(archive: Path, output: Path, *, run: str, layout: str, expected_sha256: str,
            timeout: int, max_output_bytes: int):
    """Convert a single verified archive, returning distinct original and derived hashes."""
    try:
        if (
            not isinstance(run, str) or not re.fullmatch(r"[SED]RR[0-9]{1,18}", run)
            or layout not in ("SINGLE", "PAIRED")
            or not isinstance(expected_sha256, str) or not re.fullmatch("[a-fA-F0-9]{64}", expected_sha256)
            or type(timeout) is not int or not 0 < timeout <= 2**31 - 1
            or type(max_output_bytes) is not int or not 0 < max_output_bytes < 2**62
        ):
            _fail("invalid_conversion_input")
        if (
            not isinstance(archive, Path) or not archive.is_absolute()
            or archive.name != run + ".sra" or archive.resolve(strict=True) != archive
            or not isinstance(output, Path) or not output.is_absolute()
            or ".ft" in output.parts or ".." in output.parts
            or output.parent.resolve(strict=True) != output.parent
        ):
            _fail("unsafe_conversion_path")
        if os.path.lexists(output):
            _fail("output_exists")
        deadline = time.monotonic() + timeout
        original = _regular(archive)
        source = _hashes(archive, deadline)
        if source["sha256"] != expected_sha256.lower():
            _fail("source_checksum_mismatch")
        tool = detect()
        peak = 2 * max_output_bytes
        _space(output.parent, peak)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".ft-convert-") as work:
            root = Path(work)
            raw, scratch, staged = root / "raw", root / "scratch", root / "verified"
            for folder in (raw, scratch, staged):
                folder.mkdir(mode=0o700)
            _run(tool, archive, raw, scratch, layout, peak, deadline)
            shutil.rmtree(scratch)
            names = [run + suffix + ".fastq" for suffix in (("_1", "_2") if layout == "PAIRED" else ("",))]
            if {path.name for path in raw.iterdir()} != set(names):
                _fail("conversion_layout_mismatch")
            if sum(_regular(raw / name)[-1] for name in names) > max_output_bytes:
                _fail("sra_output_limit_exceeded")
            files, total = [], 0
            for name in names:
                result = _compress(raw / name, staged / (name + ".gz"), max_output_bytes - total, deadline)
                files.append(result)
                total += result["size"]
            _check_time(deadline)
            _space(staged, 0)
            if _regular(archive) != original:
                _fail("conversion_file_changed")
            _publish(staged, output)
        return dict(
            schema_version=1, status="verified", origin="local_conversion", run_accession=run,
            layout=layout, archive=source, files=files, total_bytes=total,
        )
    except InputProblem:
        raise
    except (OSError, RuntimeError, ValueError, OverflowError):
        _fail("sra_conversion_io_failed")
