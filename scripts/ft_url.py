"""Session entry point, stores only request metadata and receipts on 206."""

import sys
import os
import re
import json
import fcntl
import time
import argparse
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from ft_public_worker import (
    identity,
    validate as validate,  # Re-exported for project intake checks.
    require,
    save,
    ROOT as ROOT,
    InputProblem,
)
from ft_relay_status import inspect_delivery
from ft_environment import receiver, setting

A = Path.home() / ".local/state/fast-transfer-url"
V = Path.home() / ".local/share/fast-transfer-private"
SSH = [
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oClearAllForwardings=yes",
    "-oConnectTimeout=12",
    "-oServerAliveInterval=30",
]


def rpc(op, msg):
    if op == "window":
        args = ["ssh", "-F", str(V / "ssh.conf"), setting("FT_SOURCE_ALIAS"), "window"]
    else:
        require(op == "sink", "direct-disabled")
        target, hostname, user, root = receiver()
        script = "ft_window"
        args = SSH + [
            target,
            f'test "$(hostname -s)" = {hostname} && test "$(id -un)" = {user} && cd '
            + root
            + ' && test "$(pwd -P)" = '
            + root
            + " && umask 077 && exec python3 -IB tools/"
            + script
            + ".py",
        ]
    t = subprocess.run(args, input=json.dumps(msg).encode(), capture_output=True, timeout=4250)
    if not t.stdout:
        raise InputProblem("worker-unavailable")
    row = json.loads(t.stdout.splitlines()[-1])
    if t.returncode and not row.get("error"):
        raise InputProblem("worker-failed")
    return row


def status(d):
    if not d.get("record"):
        result = dict(
            job=d["n"],
            state=d["event"],
            route=d.get("route"),
            verified_bytes=d.get("pos", 0),
            size=d.get("meta", {}).get("size"),
        )
        from ft_dynamic import UNCERTAIN

        # A later uncertain write supersedes any previous source retry timer.
        # Keep explicit failure evidence, except during an unresolved abort.
        if d["event"] == "abort-requested" or (
            d.get("window") and d["event"] in UNCERTAIN and not d.get("failure")
        ):
            return dict(
                result,
                reason=UNCERTAIN[d["event"]],
                failure="reconciliation-required",
                recovery="reconcile-object-and-upload",
            )
        failure = d.get("failure") or d.get("retry")
        if failure:
            result.update(reason=failure["reason"], failure=failure["category"])
            if not d.get("failure"):
                result.update(next_retry=failure["at"], attempt=failure["attempt"])
                if failure.get("blocked_by") in (
                    "operations-exhausted", "project-exhausted", "reservation-ending"
                ):
                    result["last_retry_blocker"] = failure["blocked_by"]
        return result
    r = d["record"]
    state = inspect_delivery(d["n"], r, "auto-" if d["route"] == "direct" else "r2-")
    result = dict(
        job=d["n"],
        route=d["route"],
        verification=r["verification"],
        sha256=r["sha256"],
        size=r["size"],
        delivery=state,
        state=d["event"] if state["state"] == "verified" else state["state"],
    )
    for key in ("md5", "gzip_verified"):
        if key in r:
            result[key] = r[key]
    return result


def transfer(url, expected, mode, *, cut=False, publisher_md5=None, claim=None):
    n = identity(url)
    require(mode in ("owner", "auto", "relay", "status", "budget"), "direct-disabled")
    require(not expected or re.fullmatch("[0-9a-f]{64}", expected), "hash")
    if publisher_md5 is not None:
        require(re.fullmatch("[0-9a-fA-F]{32}", publisher_md5), "invalid-md5")
        publisher_md5 = publisher_md5.lower()
    path = A / (n + ".json")
    if mode == "budget":
        from ft_dynamic import reservation_status

        return reservation_status(n, claim=claim)
    if mode == "status":
        if not path.exists():
            return dict(job=n, state="no-receipt")
        require(not path.is_symlink(), "unsafe")
        state = json.loads(path.read_bytes())
        require(
            state.get("approval") == (list(claim) if claim is not None else None), "not-reserved"
        )
        result = status(state)
        if state.get("event") in ("create-intent", "window-plan"):
            from ft_dynamic import reservation_status

            budget = reservation_status(n, claim=claim)
            if budget["reason"] == "create-release-pending":
                result.update(reason=budget["reason"], recovery=budget["recovery"])
        return result
    A.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (A / (n + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        d = (
            json.loads(path.read_bytes())
            if path.exists()
            else dict(n=n, url=url, expected=expected, history=[], event="new")
        )
        require(d["url"] == url and d["n"] == n, "binding")
        if path.exists():
            require(
                d.get("approval") == (list(claim) if claim is not None else None), "not-reserved"
            )
        if expected:
            require(not d.get("expected") or d["expected"] == expected, "checksum-conflict")
            require(
                not d.get("record") or d["record"]["sha256"] == expected,
                "checksum-conflict",
            )
            d["expected"] = expected

        def log(event):
            d.update(event=event)
            d["history"].append([event, time.time()])
            save(path, d)

        if publisher_md5 is not None:
            require(
                d.get("publisher_md5", publisher_md5) == publisher_md5
                and (not d.get("record") or d["record"].get("md5") == publisher_md5),
                "checksum-conflict",
            )
            d["publisher_md5"] = publisher_md5
        if d["event"] == "complete":
            return status(d)
        require(d.get("route") in (None, "r2"), "legacy-direct-paused")
        d["route"] = "r2"
        require(
            d["event"]
            not in (
                "staging",
                "staged",
                "receiving",
                "verified",
                "cleanup",
                "put-unknown",
            ),
            "legacy-reconcile",
        )
        from ft_dynamic import Budget, run

        if d["event"] != "received":
            # An explicit re-entry may still check an outstanding abort after
            # a source rejection. The controller preserves the original hold.
            if d.get("failure") and d.get("event") != "abort-requested":
                raise InputProblem(d["failure"]["reason"])
            Budget(n, mode == "owner", claim)
            from ft206_relay import client, ClientError

            from ft_recovery import failure_class

            try:
                run(d, log, rpc, client, ClientError, cut, mode == "owner", claim)
            except InputProblem as exc:
                # A missing journal cannot be reconstructed from a budget hold.
                if exc.code == "lost-checkpoint" and d.get("event") == "new":
                    raise
                if d.get("event") == "abort-requested" and d.get("window", {}).get("aborting"):
                    # Keep the durable intent. Direct re-entry may check absence,
                    # but the queue must not infer success from a retry timer.
                    raise
                category = failure_class(exc.code)
                rebound = exc.code == "binding" and d["event"] in ("object-bound", "window-verified")
                if rebound or category in ("source-denied", "source-http", "integrity") or exc.code in {
                    "part-outcome-unknown",
                    "completion-unknown",
                    "reconcile-create",
                    "cleanup-unknown",
                    "inventory-unknown",
                    "late-part",
                    "retained-binding",
                }:
                    d["failure"] = dict(reason=exc.code, category=category)
                    save(path, d)
                raise
        verified = status(d)
        require(verified["delivery"]["state"] == "verified", "105-check")
        log("complete")
        return dict(verified, state="complete")


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("url")
    p.add_argument("--claim", nargs=3, metavar=("PROJECT", "REQUEST", "MANIFEST_SHA256"))
    p.add_argument("--sha256")
    p.add_argument("--md5", help="expected publisher MD5 for the transferred file")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--budget", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--via-r2", action="store_true")
    a = p.parse_args()
    try:
        mode = "budget" if a.budget else "status" if a.status else "relay"
        out = transfer(a.url, a.sha256, mode, publisher_md5=a.md5, claim=a.claim)
        print(json.dumps(out))
        if a.budget:
            sys.exit(0 if out["allowed"] else 3)
        sys.exit(0 if out["state"] == "complete" else 3)
    except Exception as e:
        code = e.code if isinstance(e, InputProblem) else type(e).__name__
        if isinstance(e, BlockingIOError):
            code = "reservation-busy"
        print(json.dumps(dict(error=code)))
        sys.exit(75 if isinstance(e, BlockingIOError) else 1)
