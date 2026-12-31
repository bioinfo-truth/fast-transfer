"""Wait silently for a local relay receipt, a failure, or a progress timeout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit

DEFAULT = Path.home() / ".local/state/fast-transfer-url"


def read_order(directory, job, claim):
    if not re.fullmatch("[0-9a-f]{32}", job):
        raise ValueError
    fd = os.open(directory / (job + ".json"), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError
        row = json.load(stream)
    if row.get("approval") != claim:
        raise PermissionError
    if (
        row["n"] != job
        or hashlib.sha256(row["url"].encode()).hexdigest()[:32] != job
        or row["route"] != "r2"
        or not isinstance(row["event"], str)
    ):
        raise ValueError
    return row


def watch(directory, job, claim=None, *, interval=60, stall_after=1800):
    """Read atomic controller snapshots only. Never dispatch or verify remotely."""
    best = (-1, -1, -1)
    changed = time.monotonic()
    known = False
    while True:
        try:
            try:
                row = read_order(directory, job, claim)
                known = True
            except FileNotFoundError:
                if known:
                    raise
                row = {}
            pos = row.get("pos", 0)
            if type(pos) is not int or pos < 0:
                raise ValueError
            event = row.get("event")
            if row.get("failure") or event == "source-blocked":
                return 1, dict(status="failed", verified_bytes=pos)
            if event == "complete":
                receipt = row["record"]
                if (
                    type(receipt["size"]) is not int
                    or receipt["size"] != pos
                    or pos != row["meta"]["size"]
                    or pos <= 0
                    or receipt["url"] != row["url"]
                    or not re.fullmatch("[a-f0-9]{64}", receipt["sha256"])
                    or row.get("expected") not in (None, receipt["sha256"])
                    or row["meta"].get("expected") not in (None, receipt["sha256"])
                    or row.get("publisher_md5") not in (None, receipt.get("md5"))
                    or (
                        urlsplit(row["url"]).path.lower().endswith(".gz")
                        and receipt.get("gzip_verified") is not True
                    )
                ):
                    raise ValueError
                return 0, dict(status="complete", verified_bytes=pos)
            window = row.get("window", {})
            parts = max(len(window.get("seen", {})), len(window.get("parts", [])))
            phase = {"object-bound": 1, "window-verified": 2, "received": 3}.get(event, 0)
            current = pos, parts, phase
            now = time.monotonic()
            if current > best:
                best, changed = current, now
            left = stall_after - (now - changed)
            if left <= 0:
                return 3, dict(status="stalled", verified_bytes=pos)
            time.sleep(min(interval, left, 86400))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return 2, dict(status="unavailable")


def positive(value):
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive duration in seconds")
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", help="local 32-character relay order ID")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT)
    parser.add_argument("--claim", nargs=3, metavar=("PROJECT", "REQUEST", "MANIFEST_SHA256"))
    parser.add_argument("--interval", type=positive, default=60)
    parser.add_argument("--stall-after", type=positive, default=1800)
    args = parser.parse_args(argv)
    code, result = watch(
        args.state_dir, args.job, args.claim, interval=args.interval, stall_after=args.stall_after
    )
    print(json.dumps(result, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
