"""Persist source failures separately from uncertain storage writes."""

import math
import re
import time

from ft_public_worker import InputProblem, require, windows_digest


# The worker must positively identify a source failure. A broken SSH session
# or an ambiguous PUT never qualifies, even when it looks like a timeout.
TRANSIENT = frozenset(
    {
        "short-source",
        "source-connection",
        "ConnectionRefusedError",
        "network-unavailable",
        "TimeoutError",
        "ConnectionResetError",
        "IncompleteRead",
    }
)
SEND_TRANSIENT = frozenset(
    {"short-source", "source-connection", "ConnectionRefusedError", "source-space"}
)
# Only definitive read-side rejections qualify. Ambiguous writes and
# conflicting storage inventories must stay fenced for reconciliation.
SOURCE_HOLD = frozenset(
    {
        "source_access_denied",
        "source-access-denied",
        "source_changed",
        "source-changed",
        "wrong-range",
        "wrong-length",
        "source-validator-required",
    }
)
DELAYS = (2, 4)
COOLDOWN = 300


def failure_class(reason):
    if reason in ("source-space", "receiver-space"):
        return "capacity"
    if reason == "short-source" or reason == "IncompleteRead":
        return "source-truncated"
    if reason in TRANSIENT:
        return "source-connection"
    if reason in ("source_access_denied", "source-access-denied"):
        return "source-denied"
    if reason in (
        "source_changed",
        "source-changed",
        "part-changed",
        "hash-mismatch",
        "manifest-length",
        "wrong-range",
        "wrong-length",
        "source-validator-required",
        "window-hash",
        "transport-hash",
        "lost-checkpoint",
        "expired-offset",
        "short-recheck",
        "object-changed",
        "publisher-md5",
        "gzip-integrity",
    ):
        return "integrity"
    return "reconciliation-required"


def check_retry(d):
    retry = d.get("retry")
    if retry:
        require(time.time() >= retry["at"], "retry-pending")


def source_retry(d, log, reason, *, exhausted=None):
    previous = d.get("retry", {})
    attempt = previous.get("attempt", 0) + 1
    if attempt > len(DELAYS) + 1:
        # A new scheduling cycle starts only after the persisted cooldown.
        attempt = 1
    final = reason == "source-space" or attempt > len(DELAYS)
    delay = COOLDOWN if final else DELAYS[attempt - 1]
    d["retry"] = dict(
        reason=reason, category=failure_class(reason), attempt=attempt, at=time.time() + delay
    )
    log("source-backoff")
    if final:
        if exhausted:
            exhausted()
        raise InputProblem(reason)
    time.sleep(delay)


def part_inventory(s, budget, up, length, step):
    budget.spend(a=1)
    page = s.list_parts(**up)
    require(
        page.get("IsTruncated") is False
        and page.get("Key") == up["Key"]
        and page.get("UploadId", up["UploadId"]) == up["UploadId"],
        "inventory-unknown",
    )
    return checked_parts(page.get("Parts", []), length, step)


def creation_interval(history, *, cleanup=False):
    # Retries share the original upload. Walk back only over this session's
    # dispatches and cooldowns, never through a close, abort or another create.
    allowed = {"parts-requested", "source-backoff"}
    if cleanup:
        allowed.update(
            {"source-blocked", "parts-recorded", "complete-requested", "abort-requested"}
        )
    i = len(history) - 1
    while i > 0 and history[i][0] in allowed:
        i -= 1
    require(
        i > 0
        and history[i][0] == "upload-open"
        and history[i - 1][0] == "create-intent"
        and (cleanup or (i + 1 < len(history) and history[i + 1][0] == "parts-requested")),
        "creation-history",
    )
    stamps = [event[1] for event in history[i - 1 :]]
    require(
        all(type(t) in (int, float) and 0 < t < math.inf for t in stamps)
        and stamps == sorted(stamps),
        "creation-history",
    )
    return stamps[0], stamps[1], stamps[-1]


def checked_parts(rows, length, step):
    require(type(rows) is list, "part-inventory")
    parts = {}
    for row in rows:
        require(type(row) is dict, "part-inventory")
        idx = row.get("PartNumber")
        require(
            type(idx) is int
            and 1 <= idx <= math.ceil(length / step)
            and idx not in parts
            and type(row.get("Size")) is int
            and row["Size"] == min(step, length - (idx - 1) * step)
            and type(row.get("ETag")) is str
            and re.fullmatch(r'"[0-9a-f]{32}"', row["ETag"]),
            "part-inventory",
        )
        parts[idx] = row["ETag"]
    return parts


def check_parked_parts(d, parts):
    """No writer may add, replace or drop parts after the order yielded its slot."""
    window = d["window"]
    previous = window.get("seen", {})
    current = {str(i): tag for i, tag in parts.items()}
    require(not window.get("audited_empty") or not parts, "late-part")
    require(current.keys() <= previous.keys(), "late-part")
    require(current == previous, "part-changed")
    if "audited_prefix" in window:
        require(prefix_proof(d, parts) == window["audited_prefix"], "retained-binding")


def closed_windows_proof(d, ledger):
    """The scheduler and timer must agree before releasing a closed window."""
    event, history = d.get("event"), d.get("history")
    size, pos = d.get("meta", {}).get("size"), d.get("pos")
    require(
        d.get("route") == "r2"
        and event in ("window-closed", "checkpoint-reconciled")
        and type(history) is list
        and history
        and type(history[-1]) is list
        and len(history[-1]) == 2
        and history[-1][0] == event
        and d.get("spec")
        and "window" not in d
        and "expired_window" not in d
        and not d.get("record")
        and not d.get("failure")
        and not d.get("retry")
        and d["n"] not in ledger.get("retained", {})
        and (
            ledger.get("active") is None
            or (ledger["active"] == d["n"] and event == "window-closed")
        )
        and type(size) is int
        and type(pos) is int
        and 0 < pos <= size,
        "lost-checkpoint",
    )
    return windows_digest(d.get("windows"), pos, controller=True)


def last_checkpoint(d):
    pos = d["pos"]
    require(d.get("windows") and len(d["windows"][-1]) == 4, "lost-checkpoint")
    start, length, digest, _ = d["windows"][-1]
    require(
        type(start) is int
        and type(length) is int
        and start >= 0
        and length > 0
        and start + length == pos
        and type(digest) is str
        and re.fullmatch("[0-9a-f]{64}", digest),
        "lost-checkpoint",
    )
    return dict(start=start, length=length, sha=digest)


def verify_checkpoint(d, ask):
    """Require a byte-level receipt from the last committed window."""
    pos = d["pos"]
    previous = last_checkpoint(d)
    digest = previous["sha"]
    room = ask(
        "space",
        meta=d["meta"],
        pos=previous["start"],
        checkpoint=dict(length=previous["length"], sha=digest),
    )
    require(
        type(room.get("offset")) is int
        and room["offset"] == pos
        and room.get("last") == room.get("verified_tail") == digest,
        "lost-checkpoint",
    )
    return room


def reconcile_expiry(d, ask):
    """A sweep proves storage absence, not receipt of the outstanding window."""
    old, pos = d["expired_window"], d["pos"]
    require(not d.get("window") and type(old) is dict and old, "lost-checkpoint")
    checkpoint = {}
    length, digest = old.get("length"), old.get("sha")
    if "sha" in old:
        require(
            type(length) is int
            and 0 < length <= min(d["spec"]["width"], d["meta"]["size"] - pos)
            and type(digest) is str
            and re.fullmatch("[0-9a-f]{64}", digest)
            and type(old.get("parts")) is list
            and old["parts"],
            "lost-checkpoint",
        )
        checkpoint = dict(checkpoint=dict(length=length, sha=digest))
    receipt = ask("space", meta=d["meta"], pos=pos, **checkpoint)
    require(type(receipt.get("offset")) is int, "expired-offset")
    if receipt["offset"] != pos:
        require(
            checkpoint
            and receipt["offset"] == pos + length
            and receipt.get("last") == receipt.get("verified_tail") == digest,
            "expired-offset",
        )
        d.setdefault("windows", []).append([pos, length, digest, len(old["parts"])])
        d["pos"] = receipt["offset"]
    else:
        require(not old.get("received"), "lost-checkpoint")
        if "suffix" in receipt:
            suffix = receipt["suffix"]
            require(
                checkpoint and type(suffix) is int and 0 < suffix <= length,
                "existing-part",
            )
            repaired = ask(
                "recover-tail",
                meta=d["meta"],
                pos=pos,
                suffix=suffix,
                length=length,
                sha=digest,
                previous=last_checkpoint(d) if pos else None,
            )
            require(repaired.get("offset") == pos, "lost-checkpoint")
        if pos:
            verify_checkpoint(d, ask)
    d.pop("expired_window")


def validate_resume(d, ask, seen):
    pos, meta, window = d["pos"], d["meta"], d["window"]
    recorded = window.get("seen", {})
    require(all(seen.get(int(i)) == tag for i, tag in recorded.items()), "part-changed")
    require(all(i in seen for i in window.get("inflight", [])), "part-outcome-unknown")
    require(meta.get("tag") or meta.get("expected"), "source-validator-required")
    fresh = ask("probe", expected=d.get("expected"))
    require(all(fresh.get(k) == meta.get(k) for k in ("size", "tag", "expected")), "source-changed")
    if pos:
        room = verify_checkpoint(d, ask)
    else:
        room = ask("space", meta=meta, pos=pos)
    require(room["offset"] == pos and room["space"] >= meta["size"] - pos, "105-space-or-offset")


def park_window(d, budget, length, **binding):
    """Charge a paused window even while another order uses the slot."""
    w = d["window"]
    require(
        budget.d.get("active") == d["n"] and d["n"] not in budget.d.get("retained", {}),
        "retained-binding",
    )
    budget.d.setdefault("gross_peak", budget.d["peak"])
    budget.d["peak"] -= length
    budget.d.setdefault("retained", {})[d["n"]] = dict(
        offset=d["pos"], nonce=w["nonce"], bytes=length, **binding
    )


def release_after_failure(d, log, budget, s, up, head, length, step):
    """The source worker has returned a definite failure, with no PUT pending."""
    event = "source-blocked" if d.get("failure") else "source-backoff"
    seen = part_inventory(s, budget, up, length, step)
    w = d["window"]
    require(all(seen.get(int(i)) == tag for i, tag in w.get("seen", {}).items()), "part-changed")
    if seen:
        # Keep the original MPU. Charge the entire window, not only visible
        # parts, until its owner reclaims it or cleanup confirms absence.
        w["seen"] = {str(i): tag for i, tag in seen.items()}
        log(event)
        park_window(d, budget, length)
    else:
        budget.check(1, 1)
        # Journal the intent before a potentially lost abort response. Never
        # replay this abort or assume an absent handle based on an exception.
        w["aborting"] = True
        log("abort-requested")
        try:
            s.abort_multipart_upload(**up)
        except Exception as exc:
            raise InputProblem("cleanup-unknown") from exc
        confirm_empty_abort(d, log, budget, s, up, head)
        return
    budget.d["active"] = None
    budget.spend()


def confirm_empty_abort(d, log, budget, s, up, head):
    window = d["window"]
    require(
        window.get("aborting") is True
        and window["upload"] == up["UploadId"]
        and not window.get("seen")
        and not window.get("inflight")
        and "parts" not in window
        and budget.d.get("active") == d["n"],
        "abort-binding",
    )
    budget.spend(a=1)
    remains = s.list_multipart_uploads(Bucket=up["Bucket"], Prefix=up["Key"])
    require(
        remains.get("IsTruncated") is False and not remains.get("Uploads") and head() is None,
        "cleanup-unknown",
    )
    d.pop("window")
    log("source-blocked" if d.get("failure") else "source-backoff")
    budget.d["active"] = None
    budget.spend()


def prefix_proof(d, seen):
    """Bind a one-shot recovery decision to a previously audited inventory."""
    import hashlib
    import json

    window = d["window"]
    row = [
        d["n"],
        d["pos"],
        window["nonce"],
        window["upload"],
        d["meta"]["tag"],
        d["meta"]["size"],
        d["spec"]["step"],
        sorted(seen.items()),
    ]
    return hashlib.sha256(json.dumps(row, separators=(",", ":")).encode()).hexdigest()


def prefix_length(d, seen, proof, length, step):
    """Only a contiguous, fully audited prefix can become a shorter window."""
    require(
        d["route"] == "r2"
        and d["event"] in ("parts-requested", "source-backoff")
        and re.fullmatch(r'"[!#-~]{1,250}"', d["meta"].get("tag") or "")
        and not d["window"].get("inflight")
        and seen
        and set(seen) == set(range(1, len(seen) + 1))
        and len(seen) * step < length
        and prefix_proof(d, seen) == proof,
        "prefix-binding",
    )
    return len(seen) * step
