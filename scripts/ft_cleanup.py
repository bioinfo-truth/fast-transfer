"""Recover abandoned fast-transfer windows without touching deliveries or other prefixes."""

from datetime import datetime
import os
import sys
import json
import time
import fcntl
import re
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parents[1]),
]
from ft_public_worker import save, identity, require, InputProblem
from ft_account import authorized
from ft_recovery import (
    checked_parts,
    creation_interval,
    check_parked_parts,
    check_abort_release,
    check_abort_request,
    check_retained_window,
    closed_windows_proof,
    check_window_owner,
)
from ft_dynamic import B, check_window_object, require_period, finish_pending_release

DAY = 86400
PREFIX = "ft206-validation/dynamic-"
PATTERN = re.compile(re.escape(PREFIX) + r"([a-f0-9]{32})-(0|[1-9][0-9]*)\.bin")


def pause_retention():
    hours = os.environ.get("FT_PAUSE_RETENTION_HOURS", "24")
    require(re.fullmatch(r"[1-9][0-9]*", hours), "invalid-pause-retention")
    return int(hours) * 3600


class MeteredStore:
    """Debit the shared ledger before each inventory request under window.lock."""

    def __init__(self, store, ledger):
        self.store, self.ledger = store, ledger

    def __getattr__(self, name):
        def call(**kw):
            require(
                not self.ledger.is_symlink() and not self.ledger.stat().st_mode & 0o077,
                "unsafe-ledger",
            )
            grant = json.loads(self.ledger.read_bytes())
            require_period(grant)
            if name in ("list_parts", "list_objects_v2", "list_multipart_uploads", "head_object"):
                kind = "b" if name == "head_object" else "a"
                require(grant[kind] > 0, "operations-exhausted")
                grant[kind] -= 1
                save(self.ledger, grant)
            elif name in ("delete_object", "abort_multipart_upload"):
                require(grant["a"] >= 2, "operations-exhausted")
            else:
                raise ValueError("unexpected-operation")
            return getattr(self.store, name)(**kw)

        return call


def inventory_rows(s, bucket, prefix, *, uploads):
    """Follow the two S3 cursors separately, charging each call through MeteredStore."""
    method = s.list_multipart_uploads if uploads else s.list_objects_v2
    field = "Uploads" if uploads else "Contents"
    markers = ("KeyMarker", "UploadIdMarker") if uploads else ("ContinuationToken",)
    cursor = {}
    seen = set()
    while True:
        page = method(Bucket=bucket, Prefix=prefix, **cursor)
        rows = page.get(field, [])
        require(
            type(page.get("IsTruncated")) is bool
            and type(rows) is list
            and page.get("Prefix", prefix) == prefix
            and page.get("Bucket" if uploads else "Name", bucket) == bucket
            and page.get("CommonPrefixes", []) == []
            and all(page.get(k, v) == v for k, v in cursor.items()),
            "inventory-truncated",
        )
        if not uploads and "KeyCount" in page:
            require(
                type(page["KeyCount"]) is int and page["KeyCount"] == len(rows), "inventory-count"
            )
        for item in rows:
            require(
                isinstance(item, dict)
                and type(item.get("Key")) is str
                and (prefix == PREFIX or item["Key"].startswith(prefix))
                and ("UploadId" in item) == uploads
                and (not uploads or (type(item["UploadId"]) is str and item["UploadId"])),
                "inventory-shape",
            )
            yield item
        following = tuple(page.get("Next" + marker) for marker in markers)
        if not page["IsTruncated"]:
            require(all(value in (None, "") for value in following), "inventory-truncated")
            return
        require(
            all(type(value) is str and value for value in following)
            and (not uploads or following[0].startswith(prefix))
            and following not in seen,
            "inventory-truncated",
        )
        seen.add(following)
        cursor = dict(zip(markers, following))


def listing(s, b, prefix):
    # Return nothing until both inventories are complete. An item on a later
    # page may be a second generation of the very same key.
    out = {}
    for uploads in (False, True):
        for item in inventory_rows(s, b, prefix, uploads=uploads):
            key = item["Key"]
            if PATTERN.fullmatch(key) and key.startswith(prefix):
                out.setdefault(key, []).append(item)
    return out


def upload_hold(s, scope, item, journal, cutoff, parked):
    """Return a reason to preserve the upload, or None after proving ownership and age."""
    if not journal:
        return "unbound"
    window = journal["window"]
    original, listed = window["upload"], item["UploadId"]
    if not (
        type(original) is str
        and original
        and type(listed) is str
        and listed
        and item.get("StorageClass") == "STANDARD"
    ):
        return "unbound"
    handles = (original,)
    if original != listed:
        # A listed alias alone never establishes which generation we own.
        try:
            start, opened, _ = creation_interval(journal["history"], cleanup=True)
        except InputProblem:
            return "unbound"
        if not start <= item["Initiated"].timestamp() <= opened:
            return "unbound"
        handles = (original, listed, original)
    step = journal["spec"]["step"]
    length = min(journal["spec"]["width"], journal["meta"]["size"] - journal["pos"])
    require(type(step) is int and step > 0 and type(length) is int and length > 0, "invalid-window")
    expected = None
    seen = window.get("seen", {})
    for uid in handles:
        reply = s.list_parts(**scope, UploadId=uid)
        if (
            reply.get("Key") != scope["Key"]
            or reply.get("IsTruncated") is not False
            or reply.get("UploadId") != uid
        ):
            return "unbound"
        rows = reply.get("Parts", [])
        parts = checked_parts(rows, length, step)
        if expected is None:
            expected = parts
        elif parts != expected:
            return "unbound"
        for part in rows:
            # A worker may have written after the controller stopped. An
            # undated part needs a matching receipt in the aged local record.
            if "LastModified" not in part:
                if seen.get(str(part["PartNumber"])) != part["ETag"]:
                    return "unbound"
                continue
            modified = part["LastModified"]
            if not isinstance(modified, datetime) or modified.utcoffset() is None:
                return "unbound"
            if modified.timestamp() > cutoff:
                return "young"
    if parked or window.get("audited_empty") or "audited_prefix" in window:
        try:
            check_parked_parts(journal, expected)
        except InputProblem:
            return "unbound"
    known = {str(i): tag for i, tag in expected.items()}
    if not seen.items() <= known.items():
        return "unbound"
    if "parts" in window and window["parts"] != [
        dict(PartNumber=i, ETag=expected[i]) for i in sorted(expected)
    ]:
        return "unbound"
    return None


def reconcile(s, b, key, window, now, ttl, *, journal=None, parked=False):
    scope = dict(Bucket=b, Key=key)
    rows = listing(s, b, key).get(key, [])
    require(len(rows) <= 1, "multiple-generations")
    if not rows:
        return "absent"
    # A prefix or an old timestamp alone cannot prove ownership. Leave
    # unbound generations for review and the separately configured lifecycle.
    if not window or not re.fullmatch(r"[a-f0-9]{32}", window.get("nonce") or ""):
        return "unbound"
    if window.get("aborting") or (journal and journal.get("event") == "abort-requested"):
        # An earlier abort may have lost its reply. Never issue a second one
        # or delete a late object based on an empty-upload intent.
        return "unbound"
    item = rows[0]
    if "UploadId" in item:
        stamp = item.get("Initiated")
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            return "unbound"
        if now - stamp.timestamp() < ttl:
            return "young"
        if not window.get("upload"):
            return "unbound"
        uid = window["upload"]
        hold = upload_hold(s, scope, item, journal, now - ttl, parked)
        if hold:
            return hold
        s.abort_multipart_upload(**scope, UploadId=uid)
        action = "aborted"
    else:
        listed = item.get("LastModified")
        if not isinstance(listed, datetime) or listed.utcoffset() is None:
            return "unbound"
        if now - listed.timestamp() < ttl:
            return "young"
        h = s.head_object(**scope)
        check_window_object(window, h)
        # An identical rewrite can retain the same ETag. HEAD dates have
        # whole-second precision, while the listing may include subseconds.
        latest = h.get("LastModified")
        if not isinstance(latest, datetime) or latest.utcoffset() is None:
            return "unbound"
        if now - latest.timestamp() < ttl:
            return "young"
        if listed.replace(microsecond=0) != latest.replace(microsecond=0):
            return "unbound"
        require(
            type(item["Size"]) is int
            and h["ETag"] == item["ETag"]
            and h["ContentLength"] == item["Size"],
            "binding",
        )
        s.delete_object(**scope, IfMatch=h["ETag"])
        action = "deleted"
    require(not listing(s, b, key).get(key), "cleanup-unknown")
    return action


def clean(base, n, keys, now, get, *, inventory_complete=False, reserved=None):
    retention = pause_retention()
    path = base / (n + ".json")
    with (base / (n + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not path.is_symlink() and (not path.exists() or path.is_file()), "unsafe")
        d = json.loads(path.read_bytes()) if path.exists() else {}
        w = d.get("window")
        if not w and not keys and reserved is not None and n not in reserved:
            return
        current = None
        reconciled = d.get("event") == "relay-expired" and bool(d.get("expired_window"))
        ledger = base / "allowance.json"
        grant = json.loads(ledger.read_bytes()) if ledger.exists() else {}
        release = grant.get("active") == n
        if w or reconciled or release:
            require(
                d["route"] == "r2"
                and d["n"] == n == identity(d["url"])
                and type(d["pos"]) is int
                and d["pos"] >= 0,
                "binding",
            )
        if release and "precreate" in grant:
            finish_pending_release(base, n, d)
            return
        if d.get("event") == "abort-requested" or (w and w.get("aborting")):
            check_abort_request(d, grant)
        if release:
            check_window_owner(d, grant)
            if "abort_release" in d:
                check_abort_release(d, grant, timer=True)
        if release and w and "park_intent" in w:
            grant = finish_pending_release(base, n, d)
            release = False
        if release and d.get("event") == "window-closed":
            closed_windows_proof(d, grant, timer=True)
        if w:
            current = PREFIX + n + "-" + str(d["pos"]) + ".bin"
            keys.add(current)
            if now - max(path.stat().st_mtime, d["history"][-1][1]) < retention:
                return
        if grant and (w or release or n in grant.get("retained", {})):
            require(not ledger.is_symlink() and n in grant["jobs"], "not-reserved")
            if "account" in grant:
                authorized(grant, n, d.get("approval"))
                require(
                    d.get("meta", {}).get("size") == grant["scope"]["sizes"][n], "manifest-length"
                )
        retained = grant.get("retained", {}).get(n)
        if retained or (w and not release):
            bound = w or (reconciled and d["expired_window"])
            check_retained_window(d, retained, bound)
        if reconciled and (release or retained) and not inventory_complete:
            # The previous process may have died after saving absence but
            # before releasing the ledger. A late object is never ours to
            # delete based on the old journal. Only fresh absence can release.
            keys.add(PREFIX + n + "-" + str(d["pos"]) + ".bin")
        if release and not w and not reconciled:
            # Only this order's journal can establish its inactivity. Every
            # inventory debit and unrelated approval rewrites the shared ledger.
            event, at = d["history"][-1]
            require(event == d.get("event"), "missing-checkpoint")
            if event == "window-closed":
                receipt = d.get("close_release", {})
                offsets = [d["windows"][-1][0]]
                if not receipt and d["pos"] < d["meta"]["size"]:
                    # Older journals do not link the closed window to a nonce.
                    # The reservation could already refer to the next upload.
                    offsets.append(d["pos"])
            else:
                require(
                    event in ("source-backoff", "source-blocked")
                    and len(d["history"]) >= 2
                    and d["history"][-2][0] == "abort-requested",
                    "missing-checkpoint",
                )
                receipt = d.get("abort_release", {})
                offsets = [d["pos"]]
            targets = {PREFIX + n + "-" + str(pos) + ".bin" for pos in offsets}
            conflict = bool(targets & keys)
            if now - max(path.stat().st_mtime, at) < retention and not (
                receipt and (conflict or "recheck" in receipt)
            ):
                return
            # A later inventory can supersede the original absence receipt.
            # Fence local repair before a fresh lookup, even if it fails.
            if receipt and "recheck" not in receipt and (conflict or not inventory_complete):
                receipt["recheck"] = True
                save(path, d)
            if not inventory_complete:
                keys.update(targets)
        for key in sorted(keys):
            match = PATTERN.fullmatch(key)
            require(match and match[1] == n, "scope")
            active = key == current
            ttl = retention if active and w.get("upload") else max(retention, 3 * DAY)
            result = reconcile(
                *get(),
                key,
                w if active else None,
                now,
                ttl,
                journal=d if active else None,
                parked=bool(retained),
            )
            if result in ("young", "unbound"):
                if result == "unbound":
                    print("review-required", "unbound", flush=True)
                return
            print(
                json.dumps(dict(job=n, at=now, action=result, offset=int(match[2]))),
                flush=True,
            )
            if active:
                d["expired_window"] = d.pop("window")
                # Preserve an uncertain-write or integrity hold for operator review.
                d["event"] = "relay-expired"
                d["history"].append([d["event"], now])
                save(path, d)
        if release or retained:
            require(
                d and d.get("n") == n and d.get("route") == "r2" and not d.get("window"),
                "unresolved",
            )
            # Inventory operations can debit the same file. Never restore
            # balances from the snapshot taken before remote reconciliation.
            grant = json.loads(ledger.read_bytes())
            if release:
                require(
                    d.get("expired_window")
                    or d.get("event") in ("window-closed", "source-backoff", "source-blocked"),
                    "missing-checkpoint",
                )
                require(grant.get("active") == n, "active-changed")
                grant["active"] = None
            if retained:
                require(
                    grant["peak"] + sum(row["bytes"] for row in grant["retained"].values())
                    == grant["gross_peak"],
                    "invalid-retained",
                )
                require(grant["retained"].pop(n) == retained, "retained-changed")
                grant["peak"] += retained["bytes"]
            save(ledger, grant)


def sweep(base, connect, now, daily=False):
    retention = pause_retention()
    cache = []

    def get():
        if not cache:
            client, bucket = connect()
            cache.append((MeteredStore(client, base / "allowance.json"), bucket))
        return cache[0]

    with (base / "window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs = {}
        reserved = set()
        for p in base.glob("????????????????????????????????.json"):
            if (
                re.fullmatch("[0-9a-f]{32}", p.stem)
                and not p.is_symlink()
                and now - p.stat().st_mtime >= retention
            ):
                # Parse only inside the individual job lock in clean(). Neither
                # a concurrent update nor a damaged file can stop the batch.
                jobs[p.stem] = set()
        ledger = base / "allowance.json"
        if ledger.exists():
            require(not ledger.is_symlink(), "unsafe-ledger")
            grant = json.loads(ledger.read_bytes())
            # The cleanup journal and the allowance are separate atomic writes.
            # Revisit reserved jobs even when the preceding sweep just saved
            # relay-expired. clean() still checks locks and any live window age.
            for n in (grant.get("active"), *grant.get("retained", {})):
                if n and re.fullmatch("[0-9a-f]{32}", n):
                    reserved.add(n)
                    jobs.setdefault(n, set())
        stamp = base / "inventory.timestamp"
        due = daily or not stamp.exists() or now - stamp.stat().st_mtime >= DAY
        inventory_error = None
        if due:
            try:
                inventory = listing(*get(), PREFIX)
            except Exception as exc:
                # Never use partial discovery. Each known order still has to
                # prove its own key with independent, complete listings.
                inventory_error = exc
            else:
                for key in inventory:
                    jobs.setdefault(PATTERN.fullmatch(key)[1], set()).add(key)
        errors = 0
        for n, keys in jobs.items():
            try:
                clean(
                    base,
                    n,
                    keys,
                    now,
                    get,
                    inventory_complete=due and inventory_error is None,
                    reserved=reserved,
                )
            except BlockingIOError:
                continue
            except Exception as exc:
                print("reconcile", n, type(exc).__name__, flush=True)
                errors += 1
        if inventory_error is not None:
            raise inventory_error
        if due:
            stamp.touch()
        require(not errors, "review-required")
        print("checked", len(jobs), "inventory", due)


if __name__ == "__main__":
    os.umask(0o077)
    from ft206_relay import client

    try:
        sweep(B, client, time.time())
    except BlockingIOError:
        print("transfer-active")
    except Exception as e:
        print("cleanup-failed", type(e).__name__)
        sys.exit(1)
