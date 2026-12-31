"""Operator-only reconciliation for a timed-out window after writer expiry.

The caller holds project locks and independently checks the approved manifest,
the failed worker's exit and the original 1800-second capability policy.
Source verification uses only done parts, never a write capability.
"""

from datetime import datetime
import fcntl
import hashlib
import json
import math
import re
import time

import ft_dynamic as dyn
from ft_public_worker import identity, require, save
from ft_recovery import checked_parts, prefix_proof

CAP_SECONDS = 1800
CLOCK_MARGIN = 300
SAMPLE_GAP = 60


def _inventory(store, budget, bucket, key, upload, expected, length, step, start, opened):
    def check_parts(handle):
        budget.spend(a=1)
        page = store.list_parts(Bucket=bucket, Key=key, UploadId=handle)
        require(
            page.get("IsTruncated") is False
            and page.get("Key") == key
            and page.get("UploadId") == handle
            and (bool(expected) or page.get("Parts", []) == []),
            "parts-or-incomplete",
        )
        require(checked_parts(page.get("Parts", []), length, step) == expected, "prefix-changed")

    args = dict(Bucket=bucket, Prefix=key)
    budget.spend(a=1)
    listing = store.list_objects_v2(**args)
    require(
        listing.get("IsTruncated") is False and listing.get("Contents", []) == [],
        "object-or-incomplete",
    )
    check_parts(upload)
    budget.spend(a=1)
    listing = store.list_multipart_uploads(**args)
    rows = listing.get("Uploads", [])
    require(
        listing.get("IsTruncated") is False
        and type(rows) is list
        and len(rows) == 1
        and rows[0]["Key"] == key
        and type(rows[0].get("UploadId")) is str
        and rows[0]["UploadId"],
        "generation-conflict",
    )
    # Do not infer identity from the opaque listed ID. Require both handles
    # to be valid for this key, and bind exact initiation time to the journal.
    row = rows[0]
    stamp = row.get("Initiated")
    require(
        isinstance(stamp, datetime)
        and stamp.utcoffset() is not None
        and start <= stamp.timestamp() <= opened
        and row.get("StorageClass") == "STANDARD",
        "generation-binding",
    )
    check_parts(row["UploadId"])
    check_parts(upload)
    return (stamp.timestamp(), row["StorageClass"]), hashlib.sha256(
        row["UploadId"].encode()
    ).hexdigest()


def _check_endpoints(d, rpc):
    meta = d["meta"]
    request = dict(url=d["url"], op="space", meta=meta, pos=d["pos"])
    if d["pos"]:
        last = d["windows"][-1]
        require(
            last[0] >= 0 and last[1] > 0 and last[0] + last[1] == d["pos"], "checkpoint-changed"
        )
        request.update(pos=last[0], checkpoint=dict(length=last[1], sha=last[2]))
    room = rpc("sink", request)
    require(
        room.get("offset") == d["pos"] and room.get("space", 0) >= meta["size"] - d["pos"],
        "offset-or-space",
    )
    if d["pos"]:
        require(
            last[2] == room.get("last") == room.get("verified_tail")
            and re.fullmatch("[0-9a-f]{64}", last[2]),
            "checkpoint-changed",
        )
    fresh = rpc("window", dict(url=d["url"], op="probe", expected=d.get("expected")))
    require(
        not fresh.get("error")
        and all(fresh.get(k) == meta.get(k) for k in ("tag", "size", "expected")),
        "probe-or-version",
    )


def _verify_source_prefix(d, rpc, expected, length, step):
    # done-only requests re-read the source without issuing any PUT capability.
    size = min(len(expected) * step, length)
    result = rpc(
        "window",
        dict(
            op="send",
            url=d["url"],
            pos=d["pos"],
            meta=d["meta"],
            step=step,
            length=size,
            parts=[dict(done=tag) for tag in expected.values()],
        ),
    )
    require(
        type(result) is dict
        and set(result) == {"length", "parts", "sha"}
        and type(result.get("length")) is int
        and result["length"] == size
        and type(result["sha"]) is str
        and re.fullmatch("[0-9a-f]{64}", result["sha"])
        and result.get("parts") == [dict(PartNumber=i, ETag=tag) for i, tag in expected.items()]
        and all(type(row["PartNumber"]) is int for row in result["parts"]),
        "source-prefix-mismatch",
    )
    return result["sha"]


def park_expired_empty(job, journal_sha256, *, gate, rpc, client, claim=None):
    return _park(job, journal_sha256, {}, gate, rpc, client, claim)


def park_expired_prefix(job, journal_sha256, *, etags, gate, rpc, client, claim=None):
    """etags is the operator-reviewed contiguous list starting at part 1."""
    require(
        type(etags) in (list, tuple)
        and 1 <= len(etags) <= 4
        and all(type(tag) is str and re.fullmatch(r'"[0-9a-f]{32}"', tag) for tag in etags),
        "prefix-binding",
    )
    return _park(job, journal_sha256, dict(enumerate(etags, 1)), gate, rpc, client, claim)


def _creation_interval(history):
    # Retries share the original upload. Walk back only over this session's
    # dispatches and cooldowns, never through a close, abort or another create.
    i = len(history) - 1
    while i > 0 and history[i][0] in ("parts-requested", "source-backoff"):
        i -= 1
    require(
        i > 0
        and history[i][0] == "upload-open"
        and history[i - 1][0] == "create-intent"
        and history[i + 1][0] == "parts-requested",
        "creation-history",
    )
    stamps = [event[1] for event in history[i - 1 :]]
    require(
        all(type(t) in (int, float) and 0 < t < math.inf for t in stamps)
        and stamps == sorted(stamps),
        "creation-history",
    )
    return stamps[0], stamps[1], stamps[-1]


def _park(job, journal_sha256, expected, gate, rpc, client, claim):
    """Validate one operator-reviewed timeout and return the same MPU to the queue.

    gate() must affirm the original order, project admission and absence of
    writers, including the remote worker. No automatic timeout classification.
    """
    require(re.fullmatch("[0-9a-f]{32}", job), "binding")
    path = dyn.B / (job + ".json")
    with (dyn.B / (job + ".lock")).open("a") as order, (dyn.B / "window.lock").open("a") as relay:
        for lock in (order, relay):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not path.is_symlink() and not path.stat().st_mode & 0o077, "unsafe")
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == journal_sha256, "journal-changed")
        d = json.loads(raw)
        require(
            job == d["n"] == identity(d["url"])
            and d["route"] == "r2"
            and d["event"] == d["history"][-1][0] == "parts-requested"
            and not d.get("record")
            and d.get("failure")
            in (None, dict(reason="part-outcome-unknown", category="reconciliation-required"))
            and not d.get("expired_window"),
            "unresolved",
        )
        w = d["window"]
        spec, meta, pos = d["spec"], d["meta"], d["pos"]
        require(
            type(pos) is int
            and 0 <= pos < meta["size"]
            and re.fullmatch(r'"[!#-~]{1,250}"', meta.get("tag") or ""),
            "source-validator-required",
        )
        step, width = spec["step"], spec["width"]
        require(
            type(step) is int
            and 0 < step <= 64 * dyn.Mi
            and type(width) is int
            and step <= width <= 256 * dyn.Mi
            and width % step == 0
            and type(meta["size"]) is int,
            "invalid-window",
        )
        length = min(width, meta["size"] - pos)
        count = math.ceil(length / step)
        seen = w.get("seen")
        recorded = {str(i): tag for i, tag in expected.items()}
        require(
            1 <= count <= 4
            and set(w) == {"nonce", "upload", "seen", "inflight"}
            and len(expected) <= count
            and type(seen) is dict
            and seen.items() <= recorded.items()
            and re.fullmatch("[0-9a-f]{32}", w["nonce"])
            and type(w["upload"]) is str
            and w["upload"]
            and type(w["inflight"]) is list
            and all(type(i) is int for i in w["inflight"])
            and w["inflight"] == [i for i in range(1, count + 1) if str(i) not in seen],
            "prefix-binding" if expected else "not-empty-intent",
        )
        start, opened, dispatched = _creation_interval(d["history"])
        require(time.time() >= dispatched + CAP_SECONDS + CLOCK_MARGIN, "capability-live")
        require(gate() is True, "operator-check")
        require(d.get("approval") == (list(claim) if claim is not None else None), "not-reserved")
        budget = dyn.Budget(job, claim=claim)
        if budget.entry:
            for field, key in (("expected", "sha256"), ("publisher_md5", "md5")):
                if key in budget.entry:
                    require(d.get(field) == budget.entry[key], "checksum-conflict")
        grant = budget.d
        hold = dict(nonce=w["nonce"], offset=pos, bytes=length)
        if expected:
            hold["audited_prefix"] = prefix_proof(d, expected)
        retained = grant.setdefault("retained", {})
        # Also recover interruption between saving the debit and the journal.
        already = retained.get(job) == hold and grant.get("active") is None
        require(already or (grant.get("active") == job and job not in retained), "not-bound")
        require(budget.available >= spec["width"] * 2 + 4 * dyn.Mi, "peak-budget")
        if grant.get("scope"):
            require(grant["scope"]["sizes"][job] == meta["size"], "manifest-length")
        require(grant["end"] - time.time() > 1800 + SAMPLE_GAP, "reservation-ending")
        budget.check(10, 0)
        store, bucket = client()
        key = "ft206-validation/dynamic-" + job + "-" + str(pos) + ".bin"
        args = store, budget, bucket, key, w["upload"], expected, length, step, start, opened
        first, first_id = _inventory(*args)
        observed = time.time()
        before = time.monotonic()
        time.sleep(SAMPLE_GAP)
        require(
            time.monotonic() - before >= SAMPLE_GAP and time.time() >= observed + SAMPLE_GAP,
            "clock-change",
        )
        _check_endpoints(d, rpc)
        if expected:
            source_sha = _verify_source_prefix(d, rpc, expected, length, step)
        require(gate() is True and path.read_bytes() == raw, "operator-check")
        second, second_id = _inventory(*args)
        require(first == second, "generation-changed")
        require(path.read_bytes() == raw, "journal-changed")
        now = time.time()
        require(now >= observed + SAMPLE_GAP and grant["end"] - now > 1800, "reservation-ending")
        if not already:
            grant.setdefault("gross_peak", grant["peak"])
            grant["peak"] -= length
            retained[job] = hold
            grant["active"] = None
        budget.spend()
        # Preserve the original intent and both observations. The controller
        # must re-list, probe and check the receiver again before any new PUT.
        d.setdefault("reconciliations", []).append(
            dict(
                journal=journal_sha256,
                pos=pos,
                nonce=w["nonce"],
                dispatched=dispatched,
                requested=w.pop("inflight"),
                prior_failure=d.pop("failure", None),
                initiated=first[0],
                storage_class=first[1],
                listed_id_digests=[first_id, second_id],
            )
        )
        evidence = d["reconciliations"][-1]
        if expected:
            evidence.update(
                observed_prefix=[observed, now],
                parts=recorded,
                source_sha256=source_sha,
                prior_seen=w["seen"],
            )
            w.update(seen=recorded, audited_prefix=hold["audited_prefix"])
            reason = "expired-prefix-upload"
        else:
            evidence["observed_empty"] = [observed, now]
            w["audited_empty"] = True
            reason = "expired-empty-upload"
        d["retry"] = dict(at=now, attempt=0, category="reconciled", reason=reason)
        d["event"] = "source-backoff"
        d["history"].append([d["event"], now])
        save(path, d)
        if expected:
            return dict(offset=pos, retained=length, verified_parts=len(expected))
        return dict(offset=pos, retained=length, verified_empty=True)
