"""One private standard-storage reservation. One in-flight object; lock and journal before writes."""

import fcntl
import json
import math
import os
import re
import time
import secrets
from contextlib import nullcontext
from pathlib import Path
from ft_public_worker import identity, require, save, InputProblem, windows_digest
from ft_account import TIER, authorized, check_account, project_peak
from fast_transfer.safe_http import MAX_RETRY_AFTER
from ft_recovery import (
    COOLDOWN,
    HTTP_TRANSIENT,
    TRANSIENT,
    SEND_TRANSIENT,
    SOURCE_HOLD,
    failure_class,
    check_retry,
    closed_windows_proof,
    checkpoint_proof,
    check_precreate,
    park_window,
    commit_park,
    confirm_empty_abort,
    check_abort_release,
    check_abort_request,
    part_inventory,
    prefix_length,
    check_parked_parts,
    check_retained_window,
    check_window_owner,
    release_after_failure,
    reconcile_expiry,
    verify_checkpoint,
    last_checkpoint,
    source_retry,
    validate_resume,
)

# An unlocked ledger at one of these checkpoints needs reconciliation.
# A budget query must not advertise an uncertain write as runnable.
UNCERTAIN = {
    "create-intent": "reconcile-create",
    "parts-requested": "part-outcome-unknown",
    "complete-requested": "completion-unknown",
    "abort-requested": "cleanup-unknown",
}

Mi = 1024**2
B = Path.home() / ".local/state/fast-transfer-url"


def require_period(row):
    require(
        row["tier"] in ("STANDARD", TIER)
        and all(type(row[k]) is int and row[k] >= 0 for k in ("peak", "a", "b")),
        "invalid-allocation",
    )
    if "account" in row or row["tier"] == TIER:
        check_account(row)
        return
    require(time.gmtime(row["start"])[:2] == time.gmtime(row["end"] - 1)[:2], "renew-month")
    require(row["start"] <= time.time() < row["end"], "budget-expired")


def plan(size, space, peak):
    cap = min(space, peak // 2 - 2 * Mi, 256 * Mi)
    require(cap >= 5 * Mi, "insufficient-window")
    step = min(64 * Mi, cap // min(4, max(1, cap // (5 * Mi))))
    width = step * min(4, cap // step)
    limit = os.getenv("FT_RELAY_WINDOW_MIB")
    if limit:
        require(limit in {"16", "32", "64"}, "invalid-window-limit")
        width = step = min(int(limit) * Mi, cap)
    count = (size + width - 1) // width if size else 1
    return dict(width=width, step=step, a=count * 9 + 4, b=count * 7 + 4)


class Budget:
    def __init__(self, n, owner=False, claim=None, *, base=None):
        self.n = n
        self.path = (B if base is None else base) / "allowance.json"
        require(
            self.path.is_file()
            and not self.path.is_symlink()
            and not self.path.stat().st_mode & 0o077,
            "no-free-allocation",
        )
        self.snapshot = self.path.read_bytes()
        self.d = json.loads(self.snapshot)
        self.entry = authorized(self.d, n, claim)
        self.project = None
        require(
            n in self.d["jobs"] and (not owner or n in self.d.get("biome_owner", [])),
            "not-reserved",
        )
        require_period(self.d)
        require(self.d.get("active") in (None, n), "reservation-busy")
        retained = self.d.get("retained", {})
        require(
            isinstance(retained, dict)
            and all(
                job in self.d["jobs"] and type(row["bytes"]) is int and row["bytes"] > 0
                for job, row in retained.items()
            ),
            "invalid-retained",
        )
        # Keep peak net of parked windows so legacy readers stay conservative.
        held = sum(row["bytes"] for row in retained.values())
        require(
            self.d["peak"] + held == self.d.get("gross_peak", self.d["peak"]), "invalid-retained"
        )
        self.available = self.d["peak"] + retained.get(n, {}).get("bytes", 0)
        if self.entry:
            name = self.entry["project"]
            self.project = self.d["projects"][name]
            self.available = min(self.available, project_peak(self.d, name, n))
        self.scoped_size = self.d["scope"]["sizes"][n] if self.d.get("scope") else None

    def check_start(self, record):
        """Return the final window proof only when no storage work remains."""
        if "expired_window" in record or record.get("event") == "relay-expired":
            # The sweeper persists absence before it can release the ledger.
            # Never consume that checkpoint while the second write is pending.
            require(
                not self.d.get("active") and record["n"] not in self.d.get("retained", {}),
                "cleanup-release-pending",
            )
            require(record.get("expired_window") and not record.get("window"), "lost-checkpoint")
        held = self.d.get("retained", {}).get(self.n)
        if self.d.get("active") or held:
            require(
                record.get("n") == self.n
                and record.get("meta")
                and record.get("spec")
                and "pos" in record,
                "lost-checkpoint",
            )
        if self.d.get("active") and record.get("event") == "window-plan":
            # A restored plan cannot supersede an already issued create.
            raise InputProblem("lost-checkpoint")
        if held or not self.d.get("active"):
            check_retained_window(record, held, record.get("window"))
        final = "pos" in record and record["pos"] == record.get("meta", {}).get("size")
        pending = self.d.get("active") and record.get("event") == "window-closed"
        if final or pending:
            proof = closed_windows_proof(record, self.d)
            require(
                self.scoped_size is None or self.scoped_size == record["meta"]["size"],
                "manifest-length",
            )
            if final:
                # No more storage work. Authorization and expiry still apply.
                return proof
        if self.d.get("active"):
            # A previous write may need read-only reconciliation or cleanup.
            # Charges and capability expiry are checked at each such operation.
            return
        if "spec" in record:
            width = record["spec"]["width"]
            size, pos = record["meta"]["size"], record["pos"]
            require(self.scoped_size is None or self.scoped_size == size, "manifest-length")
            require(
                type(width) is int and width > 0 and type(pos) is int and 0 <= pos <= size,
                "invalid-window",
            )
            remaining = size - pos
            require(2 * width + 4 * Mi <= self.available, "peak-budget")
            count = (remaining + width - 1) // width
            self.check(count * 9 + 4, count * 7 + 4)
        else:
            # A single-link grant cannot know the file size before the probe.
            # Require at least the smallest viable plan and recheck the full
            # request once a trustworthy length is available.
            spec = plan(self.scoped_size or 1, self.available, self.available)
            self.check(spec["a"], spec["b"])
        require(self.d["end"] - time.time() > 1800, "reservation-ending")

    def check(self, a, b):
        require(self.d["start"] <= time.time() < self.d["end"], "budget-expired")
        require(self.d["a"] >= a and self.d["b"] >= b, "operations-exhausted")
        if self.project is not None:
            require(self.project["a"] >= a and self.project["b"] >= b, "project-exhausted")

    def spend(self, a=0, b=0):
        require(type(a) is int and type(b) is int and min(a, b) >= 0, "invalid-charge")
        self.check(a, b)
        require(self.path.read_bytes() == self.snapshot, "ledger-changed")
        self.d["a"] -= a
        self.d["b"] -= b
        if self.project is not None:
            self.project["a"] -= a
            self.project["b"] -= b
        save(self.path, self.d)
        self.snapshot = self.path.read_bytes()


def finish_pending_release(base, n, d):
    """Requires window.lock and the active order lock. Never contact either peer."""
    require(
        d.get("n") == n == identity(d["url"])
        and d.get("route") == "r2"
        and d["history"][-1][0] == d.get("event")
        and type(d.get("pos")) is int
        and d["pos"] >= 0,
        "retained-binding",
    )
    budget = Budget(n, claim=d.get("approval"), base=base)
    if "precreate" in budget.d or d.get("event") == "window-closed" or "abort_release" in d:
        require(budget.scoped_size in (None, d["meta"]["size"]), "manifest-length")
        if "precreate" in budget.d:
            check_precreate(d, budget.d)
            if d["event"] == "create-intent":
                # Keep the ledger marker through this write. A second crash
                # leaves an ordinary plan that passes the same proof.
                d.pop("window")
                d["event"] = "window-plan"
                d["history"].append([d["event"], time.time()])
                save(base / (n + ".json"), d)
            budget.d.pop("precreate")
        elif d.get("event") == "window-closed":
            require(budget.d.get("active") == n, "lost-checkpoint")
            closed_windows_proof(d, budget.d)
        else:
            check_abort_release(d, budget.d)
        budget.d["active"] = None
        budget.spend()
    else:
        commit_park(d, budget)
    return budget.d


def recover_pending_release(requester, claim):
    """A scheduler may repair a confirmed release before retrying a busy admission."""
    try:
        guard = B / "window.lock"
        require(not guard.is_symlink() and guard.is_file(), "unsafe")
        with guard.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ledger = B / "allowance.json"
            require(not ledger.is_symlink() and ledger.is_file(), "unsafe-ledger")
            grant = json.loads(ledger.read_bytes())
            authorized(grant, requester, claim)
            require(requester in grant["jobs"], "not-reserved")
            n = grant.get("active")
            if not n or not re.fullmatch("[a-f0-9]{32}", n):
                return False
            path = B / (n + ".json")
            owner = B / (n + ".lock")
            require(not owner.is_symlink() and owner.is_file(), "unsafe")
            with owner.open("rb") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                require(not path.is_symlink() and path.is_file(), "unsafe")
                d = json.loads(path.read_bytes())
                if (
                    "park_intent" not in d.get("window", {})
                    and "abort_release" not in d
                    and "precreate" not in grant
                    and d.get("event") != "window-closed"
                ):
                    return False
                finish_pending_release(B, n, d)
                return True
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        # Keep the owner's private details out of another project's response.
        # The timer reports unresolved records for review.
        return False


def check_window_object(window, obj):
    """Match HEAD to the recorded transfer, including any previously observed version."""
    nonce = obj.get("Metadata", {}).get("session", "")
    tag = obj.get("ETag")
    require(
        isinstance(nonce, str)
        and re.fullmatch("[0-9a-f]{32}", nonce)
        and nonce == window.get("nonce")
        and type(window.get("length")) is int
        and window["length"] > 0
        and type(obj.get("ContentLength")) is int
        and obj["ContentLength"] == window["length"]
        and obj.get("StorageClass", "STANDARD") == "STANDARD"
        and isinstance(tag, str)
        and re.fullmatch(r'"[a-zA-Z0-9._:-]+"|[a-zA-Z0-9._:-]+', tag)
        and window.get("etag", tag) == tag,
        "binding",
    )


def run(d, log, rpc, client, ClientError, cut=False, owner=False, claim=None):
    n = d["n"]
    url = d["url"]
    with (B / "window.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        budget = Budget(n, owner, claim)
        if claim is not None:
            require(n == identity(url), "binding")
            require(d.get("approval", list(claim)) == list(claim), "request-conflict")
            d["approval"] = list(claim)
            for field, key in (("expected", "sha256"), ("publisher_md5", "md5")):
                if key in budget.entry:
                    require(d.get(field) in (None, budget.entry[key]), "checksum-conflict")
                    d[field] = budget.entry[key]
        check_window_owner(d, budget.d)
        if budget.d.get("active") == n and (
            "precreate" in budget.d or "park_intent" in d.get("window", {}) or "abort_release" in d
        ):
            finish_pending_release(B, n, d)
            budget = Budget(n, owner, claim)
        check_retry(d)
        final_proof = budget.check_start(d)
        proof = os.environ.get("FT_RESUME_PREFIX_PROOF")
        previous = d.get("window", {})
        if d.get("event") == "abort-requested":
            check_abort_request(d, budget.d)
        if d.get("event") == "parts-requested" and "inflight" not in previous:
            require(proof, "part-outcome-unknown")
        if proof:
            require(
                budget.d.get("active") == n or n in budget.d.get("retained", {}), "prefix-binding"
            )
            require(
                d.get("window", {}).get("upload") and "parts" not in d["window"], "prefix-binding"
            )

        def ask(op, **kw):
            reply = rpc(
                "window" if op in ("probe", "send") else "sink",
                dict(op=op, url=url, **kw),
            )
            if "error" in reply:
                problem = InputProblem(reply["error"])
                if problem.code in HTTP_TRANSIENT:
                    delay = reply.get("retry_after")
                    require(
                        op in ("probe", "send")
                        and type(delay) is int
                        and 0 <= delay <= MAX_RETRY_AFTER,
                        "worker-invalid-retry",
                    )
                    problem.retry_after = delay
                raise problem
            return reply

        if d.get("event") in (
            "object-bound",
            "window-verified",
            "window-closed",
            "relay-expired",
            "checkpoint-reconciled",
        ):
            require(d.get("meta") and d.get("spec") and "pos" in d, "lost-checkpoint")
        storage = None
        if "meta" not in d:
            # Validate storage configuration before any new source probe.
            storage = client()
            while True:
                try:
                    meta = ask("probe", expected=d.get("expected"))
                    break
                except InputProblem as exc:
                    if exc.code not in TRANSIENT:
                        raise
                    source_retry(d, log, exc)
            d.pop("retry", None)
            if budget.d.get("scope"):
                require(meta["size"] == budget.d["scope"]["sizes"][n], "manifest-length")
            room = ask("space", meta=meta, pos=0)
            require(
                room["offset"] == 0 and (not meta["size"] or meta["size"] <= room["space"]),
                "105-space-or-existing",
            )
            spec = plan(meta["size"], min(room["space"], meta["space"]), budget.available)
            require(
                meta["size"] and (meta["size"] <= spec["width"] or meta["tag"] or meta["expected"]),
                "need-length-and-validator",
            )
            budget.check(spec["a"], spec["b"])
            d.update(meta=meta, spec=spec, pos=0)
            log("window-plan")
        meta = d["meta"]
        spec = d["spec"]
        retained = budget.d.get("retained", {})
        available = (
            budget.available
            if claim is not None
            else budget.d["peak"] + retained.get(n, {}).get("bytes", 0)
        )
        if not final_proof:
            require(spec["width"] * 2 + 4 * Mi <= available, "peak-budget")
        if budget.d.get("scope"):
            require(meta["size"] == budget.d["scope"]["sizes"][n], "manifest-length")
        if n in retained:
            row = retained[n]
            limit = min(spec["width"], meta["size"] - d["pos"])
            if "etag" in row:
                require(row["bytes"] <= limit, "retained-binding")
                # Don't spend a storage operation or reset the cleanup clock
                # just because the receiving disk is still full.
                room = ask("space", meta=meta, pos=d["pos"])
                require(room["offset"] == d["pos"], "offset")
                require(room["space"] >= row["bytes"], "receiver-space")
            else:
                require("parts" not in previous and row["bytes"] == limit, "retained-binding")
        elif d.get("window"):
            require(budget.d.get("active") == n, "window-not-reserved")
        if d.get("event") == "window-closed" and budget.d.get("active") == n:
            # The close receipt is durable before the separate ledger release.
            # The final window skips the loop, so repair this gap here.
            # check_start validated every closed window against this ledger.
            budget.d["active"] = None
            budget.spend()
            if not final_proof:
                budget.check_start(d)
        if d.get("event") in ("object-bound", "window-verified"):
            require(
                budget.d.get("active") == n
                and n not in retained
                and previous.get("upload")
                and previous.get("parts")
                and previous.get("completing") is True
                and previous.get("etag")
                and previous.get("nonce")
                and type(previous.get("length")) is int
                and 0 < previous["length"] <= min(spec["width"], meta["size"] - d["pos"])
                and re.fullmatch("[0-9a-f]{64}", previous.get("sha", ""))
                and previous.get("received", False) is (d["event"] == "window-verified"),
                "lost-checkpoint",
            )
            # This also covers a sink commit followed by a lost SSH reply.
            # A previous receiver without byte verification cannot authorize deletion.
            tail = dict(length=previous["length"], sha=previous["sha"])
            receipt = ask("space", meta=meta, pos=d["pos"], checkpoint=tail)
            if receipt["offset"] == d["pos"]:
                require(not previous.get("received"), "lost-checkpoint")
            else:
                require(
                    receipt["offset"] == d["pos"] + tail["length"]
                    and receipt.get("last") == receipt.get("verified_tail") == tail["sha"],
                    "lost-checkpoint",
                )
                if not previous.get("received"):
                    d.pop("retry", None)
                    previous["received"] = True
                    log("window-verified")
        if "expired_window" in d:
            reconcile_expiry(d, ask)
            log("checkpoint-reconciled")
        elif d.get("event") in ("checkpoint-reconciled", "window-closed", "window-plan") or (
            d.get("event") == "source-backoff" and not previous
        ):
            require(not previous, "lost-checkpoint")
            # Verify the last committed bytes before spending or writing again.
            # A final reply may already have been published, so never reopen it.
            if 0 < d["pos"] < meta["size"]:
                verify_checkpoint(d, ask)
        if meta["size"] is None or d["pos"] < meta["size"]:
            s, bucket = storage or client()
        while meta["size"] is None or d["pos"] < meta["size"]:
            pos = d["pos"]
            length = min(spec["width"], meta["size"] - pos) if meta["size"] else spec["width"]
            k = dict(
                Bucket=bucket,
                Key="ft206-validation/dynamic-" + n + "-" + str(pos) + ".bin",
            )

            def head():
                budget.spend(b=1)
                try:
                    return s.head_object(**k)
                except ClientError as e:
                    if str(e.response["Error"]["Code"]) in ("404", "NoSuchKey"):
                        return None
                    raise

            w = d.setdefault("window", {})
            if w.get("aborting"):
                confirm_empty_abort(d, log, budget, s, dict(k, UploadId=w["upload"]), head)
                if d.get("failure"):
                    raise InputProblem(d["failure"]["reason"])
                budget.check_start(d)
                if pos:
                    verify_checkpoint(d, ask)
                continue
            obj = head()
            if n in retained:
                if "etag" in retained[n]:
                    require(obj, "retained-object")
                    check_window_object(w, obj)
                    budget.d["peak"] += retained.pop(n)["bytes"]
                    budget.d.update(active=n, window_nonce=w["nonce"])
                    budget.spend()
                    # Persist the reclaimed object before the sink can write.
                    # A lost reply must recheck the bytes, not replay the pause.
                    w.pop("park_intent", None)
                    d.pop("retry", None)
                    log("object-bound")
                else:
                    require(not obj, "retained-object")
            if not w:
                require(not obj, "collision")
                room = ask("space", meta=meta, pos=pos)
                require(
                    room["offset"] == pos and room["space"] >= meta["size"] - pos,
                    "105-space-or-offset",
                )
                budget.check(9, 6)
                require(budget.d["end"] - time.time() > 1800, "reservation-ending")
                # Retire the prior absence receipt before reserving a new nonce,
                # including a crash between the ledger and create-intent writes.
                if "abort_release" in d or d.get("event") == "window-closed":
                    d.pop("abort_release", None)
                    d.pop("close_release", None)
                    d.pop("window")
                    log("window-plan")
                    d["window"] = w
                w["nonce"] = secrets.token_hex(16)
                budget.d.update(
                    active=n, window_nonce=w["nonce"],
                    precreate=checkpoint_proof(d, w["nonce"], "precreate"),
                )
                budget.spend()
                log("create-intent")
                # Debit and invalidate the local-only reservation atomically.
                budget.d.pop("precreate")
                budget.spend(a=1)
                w["upload"] = s.create_multipart_upload(
                    **k,
                    StorageClass="STANDARD",
                    ContentType="application/octet-stream",
                    Metadata={"session": w["nonce"]},
                )["UploadId"]
                log("upload-open")
            # A lost create response cannot be attributed by key alone.
            require("upload" in w, "reconcile-create")
            if not obj and not w.get("received"):
                up = dict(k, UploadId=w["upload"])
                if "parts" not in w:
                    seen = part_inventory(s, budget, up, length, spec["step"])
                    original_length = length
                    selected = w.get("prefix_proof") or proof
                    if selected:
                        require(not proof or proof == selected, "prefix-binding")
                        length = prefix_length(d, seen, selected, length, spec["step"])
                        # Reuse this handle and window origin. Only future windows
                        # switch geometry, after the receiver confirms the prefix.
                        remaining = meta["size"] - pos - length
                        count = math.ceil(remaining / (32 * Mi))
                        budget.check(9 * (count + 1), 7 * (count + 1))

                    if n in retained or w.get("audited_empty") or "audited_prefix" in w:
                        check_parked_parts(d, seen)

                    def defer(*, blocker=None):
                        if n in retained:
                            return
                        # A budget stop occurs before a new worker call can write
                        # parts. Only in that case is the pre-send inventory fresh.
                        if blocker:
                            d["retry"]["blocked_by"] = blocker
                        release_after_failure(
                            d, log, budget, s, up, head, original_length, spec["step"],
                            inventory=seen if blocker else None,
                        )

                    def hold_transfer(reason):
                        d.pop("retry", None)
                        d["failure"] = dict(reason=reason, category=failure_class(reason))
                        log("source-blocked")
                        defer()

                    retrying = (
                        d.get("event") == "source-backoff"
                        and d.get("retry")
                        and "inflight" not in w
                        and not selected
                    )
                    if retrying:
                        # A previous attempt may have spent the spare operations
                        # in the original plan. Leave enough for either merging
                        # or listing parts and, if empty, confirming the abort.
                        missing = math.ceil(length / spec["step"]) - len(seen)
                        try:
                            budget.check(missing + (1 if seen else 2), 3)
                        except InputProblem as exc:
                            if exc.code in ("operations-exhausted", "project-exhausted"):
                                # This list is already newer than the last PUT.
                                # A duplicate list could spend the final abort check.
                                defer(blocker=exc.code)
                            raise

                    if seen or d.get("retry") or "inflight" in w:
                        try:
                            validate_resume(d, ask, seen)
                        except InputProblem as exc:
                            # Only a definite read failure with no outstanding PUT
                            # can park this upload. Keep the entire window charged.
                            if not w.get("inflight") and (
                                exc.code in SOURCE_HOLD
                                or exc.code
                                in ("lost-checkpoint", "transport-hash", "short-recheck")
                            ):
                                hold_transfer(exc.code)
                                raise
                            if exc.code not in TRANSIENT:
                                raise
                            source_retry(d, log, exc, exhausted=defer)
                            continue

                    def check_signing_window():
                        # The probe or the durable reclaim may cross this deadline.
                        if budget.d["end"] - time.time() <= 1800:
                            if retrying:
                                defer(blocker="reservation-ending")
                            raise InputProblem("reservation-ending")

                    # Only reclaim a parked slot after revalidating its inventory,
                    # source and receiver. A conflict must not starve other jobs.
                    if n in retained:
                        check_signing_window()
                        budget.d["peak"] += retained.pop(n)["bytes"]
                        budget.d.update(active=n, window_nonce=w["nonce"])
                        budget.spend()
                        w.pop("park_intent", None)
                    check_signing_window()
                    if selected:
                        w["prefix_proof"] = selected
                    w["seen"] = {str(i): tag for i, tag in seen.items()}
                    parts = []
                    for j in range(1, math.ceil(length / spec["step"]) + 1):
                        if j in seen:
                            parts.append(dict(done=seen[j]))
                        else:
                            parts.append(
                                dict(
                                    cap=s.generate_presigned_url(
                                        "upload_part",
                                        Params=dict(up, PartNumber=j),
                                        ExpiresIn=1800,
                                    )
                                )
                            )
                    budget.spend(a=sum("cap" in p for p in parts))
                    w.pop("audited_empty", None)
                    w.pop("audited_prefix", None)
                    w["inflight"] = [i for i, part in enumerate(parts, 1) if "cap" in part]
                    log("parts-requested")
                    try:
                        result = ask(
                            "send",
                            pos=pos,
                            meta=meta,
                            length=length,
                            step=spec["step"],
                            parts=parts,
                        )
                    except InputProblem as exc:
                        if exc.code in SOURCE_HOLD:
                            w.pop("inflight")
                            hold_transfer(exc.code)
                            raise
                        if exc.code not in SEND_TRANSIENT:
                            raise
                        w.pop("inflight")
                        source_retry(d, log, exc, exhausted=defer)
                        continue
                    d.pop("retry", None)
                    w.pop("inflight")
                    require(result["length"] == length or meta["size"] is None, "size")
                    require(
                        set(result) == {"sha", "length", "parts"}
                        and re.fullmatch("[0-9a-f]{64}", result["sha"])
                        and isinstance(result["parts"], list)
                        and len(result["parts"]) == len(parts),
                        "invalid-receipt",
                    )
                    for j, part in enumerate(result["parts"], 1):
                        require(
                            set(part) == {"PartNumber", "ETag"}
                            and part["PartNumber"] == j
                            and (j not in seen or seen[j] == part["ETag"]),
                            "part-changed",
                        )
                    if selected:
                        require(
                            all("done" in p for p in parts)
                            and part_inventory(s, budget, up, original_length, spec["step"])
                            == seen,
                            "prefix-changed",
                        )
                    w.update(result)
                    log("parts-recorded")
                # Never replay a merge when the previous response was lost.
                # A matching HEAD on restart can prove that it succeeded.
                require(not w.get("completing"), "completion-unknown")
                w["completing"] = True
                budget.spend(a=1)
                log("complete-requested")
                s.complete_multipart_upload(
                    **up, MultipartUpload={"Parts": w["parts"]}, IfNoneMatch="*"
                )
                obj = head()
            if obj:
                check_window_object(w, obj)
                if "etag" not in w:
                    # Persist before calling the sink, which can fail without a receipt.
                    w["etag"] = obj["ETag"]
                    log("object-bound")
                if not w.get("received"):
                    require(budget.d["end"] - time.time() > 1800, "reservation-ending")
                    cap = s.generate_presigned_url("get_object", Params=k, ExpiresIn=1800)
                    budget.spend(b=1)
                    try:
                        ans = ask(
                            "sink",
                            previous=last_checkpoint(d) if pos else None,
                            pos=pos,
                            meta=meta,
                            length=w["length"],
                            sha=w["sha"],
                            etag=obj["ETag"],
                            cap=cap,
                        )
                    except InputProblem as exc:
                        if exc.code == "receiver-space":
                            d["retry"] = dict(
                                reason=exc.code,
                                category="capacity",
                                attempt=1,
                                at=time.time() + COOLDOWN,
                            )
                            park_window(d, log, budget, w["length"], "receiver-backoff")
                        raise
                    require(ans["offset"] == pos + w["length"], "offset")
                    d.pop("retry", None)
                    w["received"] = True
                    log("window-verified")
                budget.check(0, 1)
                s.delete_object(**k, IfMatch=obj["ETag"])
            require(w.get("received") and head() is None, "cleanup-unknown")
            d["pos"] += w["length"]
            if meta["size"] is None:
                meta["size"] = d["pos"]
            d.setdefault("windows", []).append([pos, w["length"], w["sha"], len(w["parts"])])
            if w.get("prefix_proof"):
                proof = None
                spec.update(width=32 * Mi, step=32 * Mi)
                d["prefix_reconciled"] = dict(pos=pos, length=w["length"], sha=w["sha"])
            d.pop("window")
            if "window_nonce" in budget.d:
                require(budget.d["window_nonce"] == w["nonce"], "binding")
                d["close_release"] = dict(proof=checkpoint_proof(d, w["nonce"], "closed"))
            log("window-closed")
            budget.d["active"] = None
            budget.spend()
            if cut and pos == 0 and d["pos"] < meta["size"]:
                raise SystemExit(72)
        # The last object is already confirmed absent. Lost final delivery
        # responses must not keep a storage reservation occupied.
        final_proof = final_proof or windows_digest(d.get("windows"), d["pos"], controller=True)
        rec = ask(
            "finish",
            pos=d["pos"],
            meta=meta,
            publisher_md5=d.get("publisher_md5"),
            windows_sha256=final_proof,
        )
        require("windows_sha256" in rec, "window-proof-required")
        require(rec["windows_sha256"] == final_proof, "lost-checkpoint")
        if d.get("publisher_md5"):
            require(rec.get("md5") == d["publisher_md5"], "publisher-md5")
        if url.lower().endswith(".gz"):
            require(rec.get("gzip_verified") is True, "gzip-integrity")
        require(
            rec.get("url") == url
            and type(rec.get("size")) is int
            and rec["size"] == d["pos"]
            and type(rec.get("sha256")) is str
            and re.fullmatch("[0-9a-f]{64}", rec["sha256"])
            and rec.get("verification") == meta.get("verification")
            and (not meta.get("expected") or meta["expected"] == rec["sha256"])
            and (not d.get("expected") or d["expected"] == rec["sha256"]),
            "receipt",
        )
        d.pop("close_release", None)
        d["record"] = rec
        log("received")


def reservation_status(n, owner=False, claim=None):
    """Read-only advisory view. Admission is checked again under window.lock."""
    result = {"allowed": False, "reason": "no-free-allocation"}
    try:
        lock = B / "window.lock"
        require(not lock.is_symlink(), "unsafe-ledger")
        # Keep the same snapshot through the journal read and admission check.
        # A read-only query must not create a lock file in an empty directory.
        with lock.open("rb") if lock.exists() else nullcontext() as handle:
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise InputProblem("reservation-busy") from exc
            grant = Budget(n, owner, claim)
            row = grant.d
            if grant.project is not None:
                result.update(
                    project_a=grant.project["a"],
                    project_b=grant.project["b"],
                    project_peak=project_peak(row, grant.entry["project"], n),
                )
            result.update(
                expires=row["end"],
                a=row["a"],
                b=row["b"],
                retained_bytes=sum(x["bytes"] for x in row.get("retained", {}).values()),
            )
            result["available_peak"] = grant.available
            record = B / (n + ".json")
            d = {}
            if record.exists():
                require(not record.is_symlink(), "binding")
                d = json.loads(record.read_bytes())
                require(d["n"] == n, "binding")
                if d.get("approval") != (list(claim) if claim is not None else None):
                    return dict(allowed=False, reason="not-reserved")
                require(d.get("route") in (None, "r2"), "legacy-direct-paused")
                check_window_owner(d, row)
                if row.get("active") == n and "precreate" in row:
                    check_precreate(d, row)
                    return dict(result, reason="create-release-pending", recovery="wait-for-cleanup")
                if row.get("active") == n and "park_intent" in d.get("window", {}):
                    return dict(result, reason="park-release-pending", recovery="wait-for-cleanup")
                if row.get("active") == n and "abort_release" in d:
                    check_abort_release(d, row)
                    return dict(result, reason="abort-release-pending", recovery="wait-for-cleanup")
                if d.get("event") == "abort-requested":
                    result["failure"] = "reconciliation-required"
                    raise InputProblem("cleanup-unknown")
                if d.get("failure"):
                    result["failure"] = d["failure"]["category"]
                    raise InputProblem(d["failure"]["reason"])
                if d.get("event") in UNCERTAIN:
                    result["failure"] = "reconciliation-required"
                    raise InputProblem(UNCERTAIN[d["event"]])
                if d.get("retry"):
                    result.update(next_retry=d["retry"]["at"], failure=d["retry"]["category"])
                    check_retry(d)
            if d.get("event") in ("received", "complete") and d.get("record"):
                # Completed transactions are read back through status(), never run().
                require(
                    not d.get("window")
                    and not row.get("active")
                    and n not in row.get("retained", {}),
                    "lost-checkpoint",
                )
                return dict(result, allowed=True, reason="ok", recovery="verify-delivery")
            if not d and row.get("active"):
                grant.check(0, 1)
            final_proof = grant.check_start(d)
            if final_proof:
                result["recovery"] = "verify-delivery"
            elif grant.d.get("active"):
                # A held slot is not permission to resume a write with no
                # remaining operations. Manual reconciliation still uses run().
                window = d.get("window", {})
                grant.check(0, 1)
                if not window.get("received"):
                    require(grant.d["end"] - time.time() > 1800, "reservation-ending")
                    if "parts" not in window:
                        grant.check(1, 1)
            result.update(allowed=True, reason="ok")
    except InputProblem as exc:
        result["reason"] = exc.code
        if exc.code == "reservation-busy":
            result["recovery"] = "wait-for-slot-or-reconcile-active-window"
        elif exc.code in UNCERTAIN.values() or exc.code in (
            "lost-checkpoint", "retained-binding", "abort-binding",
        ):
            result["recovery"] = "reconcile-object-and-upload"
        elif exc.code == "cleanup-release-pending":
            result["recovery"] = "wait-for-cleanup"
        elif exc.code == "retry-pending":
            result["recovery"] = "wait-for-retry"
        elif exc.code in ("operations-exhausted", "project-exhausted", "reservation-ending"):
            result["recovery"] = "wait-for-approved-budget"
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
        result = dict(allowed=False, reason="invalid-allocation")
    return result
