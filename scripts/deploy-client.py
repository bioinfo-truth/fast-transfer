"""Plan or apply a version-pinned, per-user installation of the Linux client."""

import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys


ENTRY = "~/.fast-transfer-client/ft"
SSH = (
    "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes",
    "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ControlPath=none",
    "-o", "PermitLocalCommand=no", "-o", "ConnectTimeout=15",
)
ERRORS = {
    10: "The destination needs Linux and Python 3.10 or newer.",
    11: "Unsafe or unrelated installation. Check the private directory and its ownership.",
    12: "Remote SHA-256 mismatch. Check the release before retrying.",
    13: "Client version check failed. Check --version and the executable package.",
    14: "No retained package with that SHA-256. Check the previous deployment receipt.",
    15: "Another deployment holds the lock. Check the active version before retrying.",
    16: "Remote file operation failed. Check space, permissions and the active version.",
    127: "Remote python3 unavailable. Check the login environment.",
}
UNKNOWN = "No verified reply. Check SSH access, the trusted host key and the active version before retrying."


def receive():
    """This self-contained receiver runs on the destination under python3 -ISB."""
    import sys
    if sys.platform != "linux" or sys.version_info < (3, 10):
        raise SystemExit(10)

    import fcntl
    import hashlib
    import json
    import os
    from pathlib import Path
    import re
    import stat
    import subprocess
    import tempfile

    def require(condition, code=11):
        if not condition:
            raise SystemExit(code)

    def private_file(path, mode):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == mode and info.st_nlink == 1)

    def check_digest(path):
        private_file(path, 0o500)
        require(hashlib.sha256(path.read_bytes()).hexdigest() == digest, 12)

    def verify(path, work):
        check_digest(path)
        # Run only the pinned artifact, with an empty home and no access to stdin.
        search = os.path.dirname(sys.executable) + os.pathsep + os.defpath
        try:
            result = subprocess.run(
                [str(path.absolute()), "--version", "--json"],
                env=dict(PATH=search, HOME=str(work), XDG_STATE_HOME=str(work)),
                cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=10, check=True,
            )
            report = json.loads(result.stdout)
            require(isinstance(report, dict) and report.get("version") == version, 13)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            raise SystemExit(13)
        check_digest(path)

    try:
        digest, version, rollback = json.loads(sys.stdin.buffer.readline(1024))
        require(re.fullmatch("[0-9a-f]{64}", digest) and type(rollback) is bool)
        require(re.fullmatch("[0-9][a-zA-Z0-9._+-]{0,63}", version))
        data = sys.stdin.buffer.read()
        if rollback:
            require(not data, 12)
        else:
            require(hashlib.sha256(data).hexdigest() == digest, 12)
        os.umask(0o077)
        home = Path.home()
        require(home.is_absolute() and home.stat().st_uid == os.geteuid()
                and not home.stat().st_mode & 0o022)
        root = home / ".fast-transfer-client"
        fresh = False
        if not os.path.lexists(root):
            require(not rollback, 14)
            root.mkdir(mode=0o700)
            fresh = True
        require(not root.is_symlink() and root.is_dir())
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(15)
        os.fchdir(fd)
        marker = Path(".managed-v1")
        if fresh:
            marker.touch(mode=0o600, exist_ok=False)
        require(os.path.lexists(marker))
        private_file(marker, 0o600)
        entry = Path("ft")
        previous = None
        if os.path.lexists(entry):
            require(entry.is_symlink())
            target = os.readlink(entry)
            require(re.fullmatch("ft-[0-9a-f]{64}", target))
            previous = target[3:]

        release = Path("ft-" + digest)
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=".") as directory:
            stage = Path(directory).absolute()
            if os.path.lexists(release):
                verify(release, stage)
            else:
                require(not rollback, 14)
                pending = stage / "package"
                with pending.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o500)
                    os.fsync(stream.fileno())
                verify(pending, stage)
                os.link(pending, release)  # Never overwrite an existing release.
                pending.unlink()
                os.fsync(fd)
            if previous != digest:
                link = stage / "next"
                link.symlink_to(release.name)
                os.replace(link, entry)
                os.fsync(fd)
        print(json.dumps(dict(version=version, sha256=digest, previous=previous)))
    except (OSError, ValueError, TypeError):
        raise SystemExit(16)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Preview an SSH client installation. Only --apply contacts a host.",
        allow_abbrev=False,
    )
    parser.add_argument("--host", required=True, metavar="ALIAS", help="trusted SSH config alias")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client", type=Path, metavar="FILE", help="local single-file client")
    mode.add_argument("--rollback", action="store_true", help="activate a retained package by SHA-256")
    parser.add_argument("--sha256", type=str.lower, metavar="HEX", help="trusted release SHA-256")
    parser.add_argument("--version", metavar="VERSION", help="expected client version")
    parser.add_argument("--apply", action="store_true", help="connect and activate after verification")
    args = parser.parse_args(argv)
    if not re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,63}", args.host):
        parser.error("use a trusted SSH alias like lab-transfer, without a user, address or options")
    if args.apply and not (args.sha256 and args.version):
        parser.error("--apply requires --sha256 and --version from a trusted release")
    if args.rollback and not args.sha256:
        parser.error("--rollback requires --sha256 of the retained package")
    if args.sha256 is not None and not re.fullmatch("[0-9a-f]{64}", args.sha256):
        parser.error("--sha256 must contain exactly 64 hexadecimal digits")
    if args.version is not None and not re.fullmatch("[0-9][A-Za-z0-9._+-]{0,63}", args.version):
        parser.error("invalid --version, use the client release number")

    data = b""
    if args.client:
        try:
            fd = os.open(args.client, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    parser.error("--client must name a regular file")
                # Reject an accidentally selected data file before loading it.
                first = stream.readline(64)
                if first != b"#!/usr/bin/env python3\n":
                    parser.error("expected the single-file Linux client from scripts/build-client.py")
                data = first + stream.read()
        except OSError:
            parser.error("cannot read --client, check the local file path and permissions")
        digest = hashlib.sha256(data).hexdigest()
        if args.sha256 and digest != args.sha256:
            parser.error("local SHA-256 mismatch, check the file and trusted release digest")
    else:
        digest = args.sha256
    action = "Rollback" if args.rollback else "Install"
    if not args.apply:
        print(f"Plan only. No SSH connection or changes.\n{action} on {args.host} at {ENTRY}")
        print(f"SHA-256  {digest}\nVersion  {args.version or 'provide the release version'}")
        print("Check the release, then specify --sha256, --version and --apply.")
        return 0

    # The remote shell sees fixed program text only. No user path, version or
    # package bytes appear in the command, which OpenSSH sends through a shell.
    source = inspect.getsource(receive) + "\nreceive()\n"
    command = shlex.join(["python3", "-ISB", "-c", source])
    header = json.dumps([digest, args.version, args.rollback]).encode() + b"\n"
    try:
        result = subprocess.run(
            [*SSH, "--", args.host, command], input=header + data, timeout=60,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        if result.returncode:
            return fail(ERRORS.get(result.returncode, UNKNOWN))
        reply = json.loads(result.stdout)
        if (not isinstance(reply, dict) or reply.get("version") != args.version
                or reply.get("sha256") != digest or "previous" not in reply):
            return fail(UNKNOWN)
        previous = reply["previous"]
        if previous is not None and not re.fullmatch("[0-9a-f]{64}", previous):
            return fail(UNKNOWN)
    except FileNotFoundError:
        return fail("SSH client not found. Check your local PATH.")
    except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired):
        return fail(UNKNOWN)
    print(f"{action} verified on {args.host}. Active  {ENTRY}  {args.version}\nSHA-256  {digest}")
    if previous and previous != digest:
        print(f"Previous SHA-256  {previous}")
    return 0


def fail(message):
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
