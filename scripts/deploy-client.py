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
    10: "Check the package type and target. The native client needs Linux x86_64.",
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


# The login shell executes a fixed program. Only its stdin contains the
# validated metadata and artifact bytes. No Python is needed for an ELF.
RECEIVER = r"""
set -efu
umask 077
export LC_ALL=C
unset CDPATH
[ "$(uname -s)" = Linux ] || exit 10
IFS= read -r mode
IFS= read -r digest
IFS= read -r version
valid_digest() {
    [ "${#1}" -eq 64 ] || return 1
    case "$1" in *[!0-9a-f]*) return 1;; esac
}
present() { [ -e "$1" ] || [ -L "$1" ]; }
private_file() {
    [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c %u:%a:%h -- "$1")" = "$uid:$2:1" ] || exit 11
}
check_digest() {
    private_file "$1" 500
    hash=$(sha256sum < "$1") || exit 16
    [ "${hash%% *}" = "$digest" ] || exit 12
}
valid_digest "$digest" || exit 12
case "$mode" in install|rollback) ;; *) exit 11;; esac
case "$version" in ''|*[!a-zA-Z0-9.+_-]*) exit 13;; esac
[ "${#version}" -le 64 ] || exit 13
case "$HOME" in /*) ;; *) exit 11;; esac
uid=$(id -u)
[ ! -L "$HOME" ] && cd "$HOME" || exit 11
[ "$(stat -c %u .)" = "$uid" ] || exit 11
perm=$(stat -c %a .)
[ "$((0$perm & 0022))" -eq 0 ] || exit 11
root=.fast-transfer-client
fresh=no
if ! present "$root"; then
    [ "$mode" = install ] || exit 14
    mkdir -m 700 "$root" || exit 16
    fresh=yes
fi
[ ! -L "$root" ] && cd "$root" || exit 11
[ "$(stat -c %u:%a .)" = "$uid:700" ] || exit 11
exec 9<.
flock -n 9 || exit 15
if [ "$fresh" = yes ]; then (set -C; : > .managed-v1) || exit 11; fi
private_file .managed-v1 600
previous=
if present ft; then
    [ -L ft ] || exit 11
    target=$(readlink -n ft && printf .) || exit 11
    target=${target%.}
    previous=${target#ft-}
    [ "$target" = "ft-$previous" ] && valid_digest "$previous" || exit 11
fi

stage=$(mktemp -d .stage-XXXXXXXXXX) || exit 16
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 16' HUP INT TERM
release=ft-$digest
if [ "$mode" = install ]; then
    cat > "$stage/package" || exit 16
    chmod 500 "$stage/package" || exit 16
else
    [ "$(wc -c)" -eq 0 ] || exit 12
fi
if present "$release"; then
    if [ "$mode" = install ]; then check_digest "$stage/package"; fi
    package=$release
else
    [ "$mode" = install ] || exit 14
    package=$stage/package
fi
check_digest "$package"
magic=$(od -An -tx1 -N23 "$package" | tr -d '[:space:]')
case "$magic" in
    7f454c460201010[03]????????????????0[23]003e00*) [ "$(uname -m)" = x86_64 ] || exit 10;;
    23212f7573722f62696e2f656e7620707974686f6e330a)
        env -i PATH="$PATH" python3 -ISB -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
            </dev/null 9<&- || exit 17;;
    *) exit 10;;
esac
base=$(pwd -P)
work=$base/$stage
report=$(cd "$work" && env -i PATH="$PATH" HOME="$work" TMPDIR="$work" \
    XDG_STATE_HOME="$work" "$base/$package" --version --json </dev/null 9<&-) || exit 13
check_digest "$package"
case "$report" in
    "{\"schema_version\": 1, \"version\": \"$version\"}"|"{\"schema_version\":1,\"version\":\"$version\"}") ;;
    "{\"version\": \"$version\"}"|"{\"version\":\"$version\"}") ;;
    *) exit 13;;
esac
if [ "$package" != "$release" ]; then
    sync -- "$package" || exit 16
    ln -T -- "$package" "$release" || exit 16
    rm -- "$package" || exit 16
    sync -- . || exit 16
fi
if [ "$previous" != "$digest" ]; then
    ln -s -- "$release" "$stage/next" || exit 16
    mv -Tf -- "$stage/next" ft || exit 16
    sync -- . || exit 16
fi
if [ -n "$previous" ]; then previous="\"$previous\""; else previous=null; fi
printf '{"version":"%s","sha256":"%s","previous":%s}\n' "$version" "$digest" "$previous"
"""


def package_kind(first):
    if first.startswith(b"#!/usr/bin/env python3\n"):
        return "Python zipapp"
    if (len(first) >= 20 and first[:7] == b"\x7fELF\x02\x01\x01"
            and first[7] in (0, 3) and first[16:20] in (b"\x02\x00>\x00", b"\x03\x00>\x00")):
        return "Linux x86_64 ELF"
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Preview an SSH client installation. Only --apply contacts a host.",
        allow_abbrev=False,
    )
    parser.add_argument("--host", required=True, metavar="ALIAS", help="trusted SSH config alias")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client", type=Path, metavar="FILE", help="Linux x86_64 ELF or Python zipapp")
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
                    parser.error("expected a Linux x86_64 ELF client or Python zipapp")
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
    command = shlex.join(["/bin/sh", "-c", RECEIVER])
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
