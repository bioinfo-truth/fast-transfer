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
        "object-bound",
        "window-verified",
        "window-closed",
        "source-backoff",
        "receiver-backoff",
        "received",
        "complete",
        "relay-expired",
        "checkpoint-reconciled",
    }
)


def ready(job, record, *, claim=None):
    if not isinstance(record, dict) or not isinstance(record.get("event", "new"), str):
        return "review"
    if record and record.get("approval") != (list(claim) if claim is not None else None):
        return "not-reserved"
    if record and record.get("n", job) != job:
        return "binding"
    if record.get("route") == "direct":
        return "direct-paused"
    if record.get("event") == "abort-requested":
        return "cleanup-unknown"
    if record.get("failure"):
        failure = record["failure"]
        reason = failure.get("reason") if isinstance(failure, dict) else None
        return reason if isinstance(reason, str) and reason and reason != "ok" else "review"
    if record.get("event") == "create-intent":
        if ft_dynamic.reservation_status(job, claim=claim)["reason"] == "create-release-pending":
            return "create-release-pending"
    if record.get("window") and record.get("event") in ft_dynamic.UNCERTAIN:
        return ft_dynamic.UNCERTAIN[record["event"]]
    if record.get("event", "new") not in RESUMABLE:
        return "review"
    if record.get("event") in ("received", "complete"):
        return "ok"
    return ft_dynamic.reservation_status(job, claim=claim)["reason"]


def dispatch_ready(job, record, *, claim=None):
    reason = ready(job, record, claim=claim)
    if reason in (
        "reservation-busy", "park-release-pending", "abort-release-pending", "create-release-pending"
    ) and ft_dynamic.recover_pending_release(job, claim):
        if reason == "create-release-pending":
            # The on-disk plan can supersede the caller's stale create intent.
            return ft_dynamic.reservation_status(job, claim=claim)["reason"]
        return ready(job, record, claim=claim)
    return reason


def candidates(jobs, load, *, claim=None):
    """Report a separate reason for each blocked job, never block the whole group."""
    allowed, blocked = [], {}
    for job in jobs:
        try:
            record = load(job)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            # Never translate unreadable state into a new order.
            blocked[job] = "review"
            continue
        reason = dispatch_ready(job, record, claim=claim)
        if reason == "ok":
            allowed.append(job)
        else:
            blocked[job] = reason
    return allowed, blocked


def transfer(ft, url, expected=None, *, publisher_md5=None, claim=None):
    """The caller still checks project ownership and its exact approved manifest."""
    job = identity(url)
    with (ft.A / "relay-dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = ft.A / (job + ".json")
        if path.is_symlink():
            raise ValueError("unsafe")
        try:
            state = json.loads(path.read_bytes()) if path.exists() else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PermissionError("review") from exc
        reason = dispatch_ready(job, state, claim=claim)
        if reason != "ok":
            raise PermissionError(reason)
        if claim is not None:
            return ft.transfer(url, expected, "relay", publisher_md5=publisher_md5, claim=claim)
        if publisher_md5 is not None:
            return ft.transfer(url, expected, "relay", publisher_md5=publisher_md5)
        return ft.transfer(url, expected, "relay")


class DispatchRound:
    """Order groups by last successful dispatch, with one shared slot per tick.

    The project retains all gates, the per-job last timestamps and the locks.
    A group with no ready candidate simply passes its turn to the next group.
    """

    def __init__(self, previous):
        self.previous = previous
        self.dispatched = False

    def ordered(self, groups, members):
        def last_dispatch(group):
            return max(
                (self.previous.get(name, {}).get("last", 0) for name in members(group)),
                default=0,
            )

        return sorted(groups, key=last_dispatch)

    def start(self, launch, name):
        if self.dispatched:
            raise BlockingIOError("relay-busy")
        launch(name)
        self.dispatched = True
