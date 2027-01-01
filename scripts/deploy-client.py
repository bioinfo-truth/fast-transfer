"""Plan or apply a version-pinned, per-user installation of the Linux client."""

import argparse
import hashlib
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
    10: "Check the package type and target. Use a matching Linux x86_64 or ARM64 client.",
    11: "Unsafe or unrelated installation. Check the private directory and its ownership.",
    12: "Remote SHA-256 mismatch. Check the release before retrying.",
    13: "Client version check failed. Check --version and the executable package.",
    14: "No retained package with that SHA-256. Check the previous deployment receipt.",
    15: "Another deployment holds the lock. Check the active version before retrying.",
    16: "Remote file operation failed. Check space, permissions and the active version.",
    17: "This zipapp requires Python 3.10 or newer. Use a compatible package.",
    127: "A remote shell utility is unavailable. Check the Linux prerequisites.",
}
UNKNOWN = "No verified reply. Check SSH access, the trusted host key and the active version before retrying."


# Only this reviewed, fixed receiver from the companion installer may run
# over SSH. Local paths, user input and package bytes are passed separately.
RECEIVER_SHA256 = "fe47aea671372bf817917e61ef8b480e8c19f29ae820b835f5f9976d7ebd0d02"
BEGIN = b"# BEGIN FT RECEIVER\n"
END = b"# END FT RECEIVER\n"


def receiver():
    path = Path(__file__).resolve().with_name("install-client.sh")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        data = stream.read(128 * 1024)
    if len(data) >= 128 * 1024 or data.count(BEGIN) != 1 or data.count(END) != 1:
        raise ValueError
    body = data.split(BEGIN)[1].split(END)[0]
    if hashlib.sha256(body).hexdigest() != RECEIVER_SHA256:
        raise ValueError
    return body.decode("ascii") + "ft_receive\n"


def package_kind(first):
    if first.startswith(b"#!/usr/bin/env python3\n"):
        return "Python zipapp"
    if (len(first) >= 20 and first[:7] == b"\x7fELF\x02\x01\x01"
            and first[7] in (0, 3) and first[16:18] in (b"\x02\x00", b"\x03\x00")):
        return {62: "Linux x86_64 ELF", 183: "Linux ARM64 ELF"}.get(int.from_bytes(first[18:20], "little"))
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Preview an SSH client installation. Only --apply contacts a host.",
        allow_abbrev=False,
    )
    parser.add_argument("--host", required=True, metavar="ALIAS", help="trusted SSH config alias")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client", type=Path, metavar="FILE", help="Linux x86_64 or ARM64 ELF or Python zipapp")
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
    kind = "retained client"
    if args.client:
        try:
            fd = os.open(args.client, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    parser.error("--client must name a regular file")
                # Reject an accidentally selected data file before loading it.
                first = stream.read(64)
                kind = package_kind(first)
                if not kind:
                    parser.error("expected a Linux x86_64 or ARM64 ELF client or Python zipapp")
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
        print(f"Plan only. No SSH connection or changes.\n{action} {kind} on {args.host} at {ENTRY}")
        print(f"SHA-256  {digest}\nVersion  {args.version or 'provide the release version'}")
        print("Check the release, then specify --sha256, --version and --apply.")
        return 0

    # The remote shell sees fixed program text only. No user path, version or
    # package bytes appear in the command, which OpenSSH sends through a shell.
    try:
        command = shlex.join(["/bin/sh", "-c", receiver()])
    except (OSError, RuntimeError, ValueError):
        return fail("No SSH connection. Place the matching trusted install-client.sh beside deploy-client.py.")
    header = f"{action.lower()}\n{digest}\n{args.version}\n".encode("ascii")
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
