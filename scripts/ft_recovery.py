"""Persist source failures separately from uncertain storage writes."""

import hashlib
import json
import math
import re
import time

from ft_public_worker import InputProblem, require, windows_digest


# The worker must positively identify a source failure. A broken SSH session
# or an ambiguous PUT never qualifies, even when it looks like a timeout.
HTTP_TRANSIENT = frozenset({"source-throttled", "source-unavailable"})
HTTP_HOLD = frozenset({"source-http-rejected", "source-retry-invalid"})
TRANSIENT = HTTP_TRANSIENT | frozenset(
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
SEND_TRANSIENT = HTTP_TRANSIENT | frozenset(
    {"short-source", "source-connection", "ConnectionRefusedError", "source-space"}
)
# Only definitive read-side rejections qualify. Ambiguous writes and
# conflicting storage inventories must stay fenced for reconciliation.
SOURCE_HOLD = HTTP_HOLD | frozenset(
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
    if reason in HTTP_TRANSIENT:
        return reason
    if reason in HTTP_HOLD:
        return "source-http"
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


def source_retry(d, log, error, *, exhausted=None):
    reason = error.code
    retry_after = getattr(error, "retry_after", 0)
    previous = d.get("retry", {})
    attempt = previous.get("attempt", 0) + 1
    if attempt > len(DELAYS) + 1:
        # A new scheduling cycle starts only after the persisted cooldown.
        attempt = 1
    # Do not sleep while holding a shared slot for a server-directed delay.
    final = reason in ("source-space", "source-throttled") or retry_after > 0 or attempt > len(DELAYS)
    delay = max(COOLDOWN, retry_after) if final else DELAYS[attempt - 1]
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
        and type(up["UploadId"]) is str
        and up["UploadId"]
        and page.get("UploadId") == up["UploadId"]
        and page.get("Bucket", up["Bucket"]) == up["Bucket"],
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


def checkpoint_proof(d, nonce, phase):
    """Bind a pre-create reservation or confirmed deletion to this exact checkpoint."""
    data = [
        phase, d["n"], nonce, d.get("approval"), d["meta"], d["spec"], d["pos"],
        d.get("windows"), d.get("retry"),
    ]
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def check_precreate(d, ledger):
    """The create debit removes this marker before the first possible request."""
    nonce = ledger.get("window_nonce")
    event = d.get("event")
    require(
        ledger.get("active") == d["n"]
        and d["n"] not in ledger.get("retained", {})
        and type(nonce) is str and re.fullmatch("[a-f0-9]{32}", nonce)
        and event in ("window-plan", "create-intent", "checkpoint-reconciled", "source-backoff")
        and d.get("route") == "r2"
        and d.get("history") and d["history"][-1][0] == event
        and not ({"record", "expired_window", "close_release", "abort_release", "failure"} & d.keys())
        and (d.get("window") == {"nonce": nonce} if event == "create-intent" else "window" not in d)
        and ledger.get("precreate") == checkpoint_proof(d, nonce, "precreate"),
        "lost-checkpoint",
    )
    check_open_offset(d, "lost-checkpoint")


def closed_windows_proof(d, ledger, *, timer=False):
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
    digest = windows_digest(d.get("windows"), pos, controller=True)
    if ledger.get("active"):
        receipt = d.get("close_release")
        if "close_release" not in d:
            # A pre-upgrade journal cannot prove which session closed. Only
            # the timer may reconcile it using fresh remote inventories.
            require(timer, "cleanup-release-pending")
        else:
            nonce = ledger.get("window_nonce")
            require(
                isinstance(receipt, dict)
                and type(nonce) is str
                and re.fullmatch("[a-f0-9]{32}", nonce)
                and receipt.get("proof") == checkpoint_proof(d, nonce, "closed")
                and "abort_release" not in d,
                "lost-checkpoint",
            )
            require(timer or "recheck" not in receipt, "cleanup-release-pending")
    return digest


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


def check_window_owner(d, grant):
    """Old ledgers lack a window nonce. New ones must match even on cleanup re-entry."""
    if grant.get("active") and "window_nonce" in grant:
        window = d.get("window") or d.get("expired_window")
        if window:
            require(
                grant["active"] == d["n"]
                and isinstance(grant["window_nonce"], str)
                and re.fullmatch("[0-9a-f]{32}", grant["window_nonce"])
                and grant["window_nonce"] == window.get("nonce"),
                "binding",
            )


def park_proof(d, event, length):
    """Bind the paused inventory and order, independent of later probe retries."""
    row = [
        event,
        length,
        d["n"],
        d["pos"],
        d["meta"],
        d["spec"],
        d.get("approval"),
        d.get("failure"),
        {k: v for k, v in d["window"].items() if k != "park_intent"},
    ]
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def check_retained_window(d, row, window):
    """Verify the paused generation before dispatch, expiry or releasing its charge."""
    if row is None:
        require(
            not window or not {"park_intent", "audited_prefix", "audited_empty"}.intersection(window),
            "retained-binding",
        )
        return
    require(
        isinstance(window, dict)
        and window.get("upload")
        and row["nonce"] == window.get("nonce")
        and row["offset"] == d.get("pos")
        and type(row["bytes"]) is int
        and row["bytes"] > 0
        and row.get("audited_prefix") == window.get("audited_prefix"),
        "retained-binding",
    )
    if "etag" in row:
        require(
            row["etag"] == window.get("etag")
            and window.get("parts")
            and not window.get("received")
            and window.get("length") == row["bytes"],
            "retained-binding",
        )
    if "audited_prefix" in row:
        # This also covers a two-sample audit with zero confirmed parts.
        seen = window.get("seen", {})
        require(
            type(seen) is dict
            and set(seen) == {str(i + 1) for i in range(len(seen))}
            and bool(window.get("audited_empty")) == (not seen),
            "retained-binding",
        )
        audited = {int(i): tag for i, tag in seen.items()}
        require(
            prefix_proof(dict(d, window=window), audited) == row["audited_prefix"],
            "retained-binding",
        )
    # Manual audits and pre-intent journals have separate evidence. A new
    # ledger must never silently downgrade to that path if the intent is lost.
    if "park_intent" not in window and "park_proof" not in row:
        return
    intent = window.get("park_intent")
    require(
        isinstance(intent, dict)
        and type(intent.get("bytes")) is int
        and intent["bytes"] == row["bytes"]
        and intent.get("proof")
        and row.get("park_proof", intent["proof"]) == intent["proof"]
        and ("etag" in row) == ("etag" in window),
        "retained-binding",
    )
    # A later probe can set a failure, and expiry moves the same window
    # into expired_window. Neither may change the original parked inventory.
    original = dict(d, window=window, failure=None)
    event = "receiver-backoff" if "etag" in row else "source-backoff"
    valid = park_proof(original, event, row["bytes"]) == intent["proof"]
    if not valid and d.get("failure") and "etag" not in row:
        valid = park_proof(dict(d, window=window), "source-blocked", row["bytes"]) == intent["proof"]
    require(valid, "retained-binding")


def commit_park(d, budget):
    """Under both locks, convert the active slot into one charged paused window."""
    w, grant, n = d["window"], budget.d, d["n"]
    event = d["event"]
    intent = w["park_intent"]
    length = intent["bytes"]
    require(
        grant.get("active") == n
        and n not in grant.get("retained", {})
        and grant.get("window_nonce") == w["nonce"]
        and re.fullmatch("[a-f0-9]{32}", w["nonce"])
        and w.get("upload")
        and not w.get("received")
        and not w.get("aborting")
        and "inflight" not in w
        and "expired_window" not in d
        and type(length) is int
        and 0 < length <= budget.available
        and (budget.scoped_size is None or budget.scoped_size == d["meta"]["size"])
        and intent["proof"] == park_proof(d, event, length),
        "retained-binding",
    )
    limit = min(d["spec"]["width"], d["meta"]["size"] - d["pos"])
    row = dict(offset=d["pos"], nonce=w["nonce"], bytes=length, park_proof=intent["proof"])
    if event == "receiver-backoff":
        require(
            w.get("etag")
            and w.get("parts")
            and w.get("completing") is True
            and w["length"] == length <= limit
            and d["retry"]["reason"] == "receiver-space",
            "retained-binding",
        )
        row["etag"] = w["etag"]
    else:
        require(
            (
                (event == "source-backoff" and d.get("retry"))
                or (event == "source-blocked" and d.get("failure"))
            )
            and w.get("seen")
            and "parts" not in w
            and "etag" not in w
            and length == limit,
            "retained-binding",
        )
    grant.setdefault("gross_peak", grant["peak"])
    grant["peak"] -= length
    grant.setdefault("retained", {})[n] = row
    grant["active"] = None
    budget.spend()


def park_window(d, log, budget, length, event):
    """Persist the intent only after a definite outcome and before the ledger write."""
    w = d["window"]
    if "window_nonce" not in budget.d:
        # An already active window from an older controller has no nonce in the ledger.
        budget.d["window_nonce"] = w["nonce"]
        budget.spend()
    w["park_intent"] = dict(bytes=length, proof=park_proof(d, event, length))
    log(event)
    commit_park(d, budget)


def release_after_failure(d, log, budget, s, up, head, length, step, *, inventory=None):
    """Use inventory taken under the lock *after* the last failed source request."""
    event = "source-blocked" if d.get("failure") else "source-backoff"
    w = d["window"]
    require("inflight" not in w, "part-outcome-unknown")
    seen = part_inventory(s, budget, up, length, step) if inventory is None else inventory
    require(all(seen.get(int(i)) == tag for i, tag in w.get("seen", {}).items()), "part-changed")
    if seen:
        # Keep the original MPU. Charge the entire window, not only visible
        # parts, until its owner reclaims it or cleanup confirms absence.
        w["seen"] = {str(i): tag for i, tag in seen.items()}
        park_window(d, log, budget, length, event)
    else:
        budget.check(1, 1)
        # Journal the intent before a potentially lost abort response. Never
        # replay this abort or assume an absent handle based on an exception.
        w["aborting"] = True
        w["abort_proof"] = abort_proof(d, w["nonce"], w["upload"])
        log("abort-requested")
        check_abort_request(d, budget.d)
        try:
            s.abort_multipart_upload(**up)
        except Exception as exc:
            raise InputProblem("cleanup-unknown") from exc
        confirm_empty_abort(d, log, budget, s, up, head)


def abort_proof(d, nonce, upload, request=None):
    """Bind the two absence checks to the specific empty upload and source stop."""
    data = [
        d["n"], nonce, upload, request, d.get("approval"), d["meta"], d["spec"],
        d["pos"], d.get("windows"), d.get("retry"), d.get("failure"),
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_abort_release(d, grant, *, timer=False):
    """Requires both locks for a release. A request alone is never a receipt."""
    receipt = d.get("abort_release")
    event = "source-blocked" if d.get("failure") else "source-backoff"
    history = d.get("history", [])
    require(
        isinstance(receipt, dict)
        and d.get("event") == event
        and (d.get("failure") or d.get("retry"))
        and len(history) >= 2
        and history[-1][0] == event
        and history[-2][0] == "abort-requested"
        and "window" not in d and "expired_window" not in d and "record" not in d
        and grant.get("active") == d["n"]
        and d["n"] not in grant.get("retained", {})
        and type(receipt.get("upload")) is str and receipt["upload"]
        and type(receipt.get("nonce")) is str
        and re.fullmatch("[a-f0-9]{32}", receipt["nonce"])
        and receipt["nonce"] == grant.get("window_nonce")
        and receipt.get("proof") == abort_proof(
            d, receipt["nonce"], receipt["upload"], history[-2]
        ),
        "abort-binding",
    )
    check_open_offset(d)
    require(timer or "recheck" not in receipt, "cleanup-release-pending")


def check_open_offset(d, code="abort-binding"):
    require(type(d.get("pos")) is int and 0 <= d["pos"] < d["meta"]["size"], code)
    if d["pos"]:
        windows_digest(d.get("windows"), d["pos"], controller=True)
    else:
        require(not d.get("windows"), "lost-checkpoint")


def check_abort_request(d, grant):
    """An old intent may be rechecked, but cannot authorize another mutation."""
    window = d.get("window", {})
    require(
        d.get("event") == "abort-requested"
        and d.get("history")
        and d["history"][-1][0] == "abort-requested"
        and window.get("aborting") is True
        and type(window.get("upload")) is str and window["upload"]
        and not window.get("seen")
        and "inflight" not in window and "parts" not in window
        and not ({"expired_window", "record", "abort_release"} & d.keys())
        and d["n"] not in grant.get("retained", {})
        and grant.get("active") == d["n"]
        and ("abort_proof" not in window or window["abort_proof"] == abort_proof(
            d, window["nonce"], window["upload"]
        )),
        "abort-binding",
    )
    check_window_owner(d, grant)
    check_open_offset(d)


def confirm_empty_abort(d, log, budget, s, up, head):
    check_abort_request(d, budget.d)
    window = d["window"]
    require(window["upload"] == up["UploadId"], "abort-binding")
    budget.spend(a=1)
    remains = s.list_multipart_uploads(Bucket=up["Bucket"], Prefix=up["Key"])
    require(
        remains.get("IsTruncated") is False
        and remains.get("Bucket", up["Bucket"]) == up["Bucket"]
        and remains.get("Prefix", up["Key"]) == up["Key"]
        and remains.get("NextKeyMarker") in (None, "")
        and remains.get("NextUploadIdMarker") in (None, "")
        and remains.get("CommonPrefixes", []) == []
        and remains.get("Uploads", []) == []
        and head() is None,
        "cleanup-unknown",
    )
    # Only the current controller's nonce can support local crash recovery.
    # Older ledgers still require the timer's fresh inventory after a crash.
    if "window_nonce" in budget.d:
        nonce, upload = window["nonce"], window["upload"]
        require(budget.d["window_nonce"] == nonce, "abort-binding")
        d["abort_release"] = dict(
            nonce=nonce, upload=upload,
            proof=abort_proof(d, nonce, upload, d["history"][-1]),
        )
    d.pop("window")
    log("source-blocked" if d.get("failure") else "source-backoff")
    budget.d["active"] = None
    budget.spend()


def prefix_proof(d, seen):
    """Bind a one-shot recovery decision to a previously audited inventory."""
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
