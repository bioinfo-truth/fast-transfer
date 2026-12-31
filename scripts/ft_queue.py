"""Relay-only adapter for approved project queues, no source fallback."""

import fcntl
import json
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import ft_dynamic
from ft_public_worker import identity

# An interrupted write needs reconciliation before the queue can start it.
# A documented source error can re-enter via the same session after its timer.
RESUMABLE = frozenset(
    {
        "new",
        "window-plan",
        "window-closed",
        "source-backoff",
        "received",
        "complete",
        "relay-expired",
    }
)


def ready(job, record):
    if record and record.get("n", job) != job:
        return "binding"
    if record.get("route") == "direct":
        return "direct-paused"
    if record.get("failure"):
        return record["failure"]["reason"]
    if record.get("event", "new") not in RESUMABLE:
        return "review"
    if record.get("event") in ("received", "complete"):
        return "ok"
    return ft_dynamic.reservation_status(job)["reason"]


def candidates(jobs, load):
    """Report a separate reason for each blocked job, never block the whole group."""
    allowed, blocked = [], {}
    for job in jobs:
        reason = ready(job, load(job))
        if reason == "ok":
            allowed.append(job)
        else:
            blocked[job] = reason
    return allowed, blocked


def transfer(ft, url, expected=None):
    """The caller still checks project ownership and its exact approved manifest."""
    job = identity(url)
    with (ft.A / "relay-dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = ft.A / (job + ".json")
        if path.is_symlink():
            raise ValueError("unsafe")
        state = json.loads(path.read_bytes()) if path.exists() else {}
        reason = ready(job, state)
        if reason != "ok":
            raise PermissionError(reason)
        return ft.transfer(url, expected, "relay")
