"""Operator-only reconciliation for an expired, empty, timed-out window.

The caller holds project locks and independently checks the approved manifest,
the failed worker's exit and the original 1800-second capability policy.
This module cannot send bytes, abort, delete, create, complete or deliver.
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

CAP_SECONDS = 1800
CLOCK_MARGIN = 300
SAMPLE_GAP = 60


def _empty_parts(store, budget, bucket, key, upload):
    budget.spend(a=1)
    page = store.list_parts(Bucket=bucket, Key=key, UploadId=upload)
    require(
        page.get("IsTruncated") is False
        and page.get("Key") == key
        and page.get("UploadId") == upload
        and not page.get("Parts"),
        "parts-or-incomplete",
    )


def _inventory(store, budget, bucket, key, upload, start, opened):
    args = dict(Bucket=bucket, Prefix=key)
    budget.spend(a=1)
    listing = store.list_objects_v2(**args)
    require(
        listing.get("IsTruncated") is False and not listing.get("Contents"), "object-or-incomplete"
    )
    # Bracket the unique listing with checks on the original create receipt.
    _empty_parts(store, budget, bucket, key, upload)
    budget.spend(a=1)
    listing = store.list_multipart_uploads(**args)
    rows = listing.get("Uploads", [])
    require(
        listing.get("IsTruncated") is False
        and len(rows) == 1
        and rows[0]["Key"] == key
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
    _empty_parts(store, budget, bucket, key, row["UploadId"])
    _empty_parts(store, budget, bucket, key, upload)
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


def park_expired_empty(job, journal_sha256, *, gate, rpc, client, claim=None):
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
            and not d.get("failure")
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
        length = min(spec["width"], meta["size"] - pos)
        count = math.ceil(length / spec["step"])
        require(
            1 <= count <= 4
            and set(w) == {"nonce", "upload", "seen", "inflight"}
            and not w["seen"]
            and re.fullmatch("[0-9a-f]{32}", w["nonce"])
            and w["upload"]
            and w["inflight"] == list(range(1, count + 1)),
            "not-empty-intent",
        )
        history = d["history"][-3:]
        require(
            [event[0] for event in history] == ["create-intent", "upload-open", "parts-requested"],
            "creation-history",
        )
        start, opened, dispatched = (event[1] for event in history)
        require(0 < start <= opened <= dispatched, "creation-history")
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
        first, first_id = _inventory(store, budget, bucket, key, w["upload"], start, opened)
        observed = time.time()
        before = time.monotonic()
        time.sleep(SAMPLE_GAP)
        require(
            time.monotonic() - before >= SAMPLE_GAP and time.time() >= observed + SAMPLE_GAP,
            "clock-change",
        )
        _check_endpoints(d, rpc)
        require(gate() is True and path.read_bytes() == raw, "operator-check")
        second, second_id = _inventory(store, budget, bucket, key, w["upload"], start, opened)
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
                observed_empty=[observed, now],
                initiated=first[0],
                storage_class=first[1],
                listed_id_digests=[first_id, second_id],
            )
        )
        w["audited_empty"] = True
        d["retry"] = dict(at=now, attempt=0, category="reconciled", reason="expired-empty-upload")
        d["event"] = "source-backoff"
        d["history"].append([d["event"], now])
        save(path, d)
        return dict(offset=pos, retained=length, verified_empty=True)
