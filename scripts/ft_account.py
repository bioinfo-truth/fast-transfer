"""Operator-approved account snapshots and manifest authorizations. No network I/O."""

import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager

from ft_public_worker import identity, require, save

TIER = "STANDARD-account-v1"
UNITS = ("peak", "a", "b")


def label(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value), "invalid-id")
    return value


def quota(value):
    require(
        isinstance(value, dict)
        and set(value) == set(UNITS)
        and all(type(v) is int and v >= 0 for v in value.values()),
        "unknown-allowance",
    )
    return value.copy()


def check_account(row):
    """Validate the same storage binding used by the actual R2 adapter."""
    require(row["tier"] == TIER, "invalid-allocation")
    snapshot = row["account"]
    require(
        isinstance(snapshot["storage_pin"], str)
        and snapshot["storage_pin"] == os.environ.get("FT_STORAGE_PIN")
        and re.fullmatch("[0-9a-f]{64}", snapshot["storage_pin"]),
        "storage-binding",
    )
    require(
        snapshot["period_start"]
        <= snapshot["observed_at"]
        == row["start"]
        <= time.time()
        < row["end"]
        == snapshot["valid_until"]
        <= snapshot["period_end"],
        "budget-expired",
    )


@contextmanager
def edit(base):
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(
        base.resolve() == base
        and base.stat().st_uid == os.getuid()
        and not base.stat().st_mode & 0o077,
        "unsafe-ledger",
    )
    path = base / "allowance.json"
    with (base / "window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not path.is_symlink(), "unsafe-ledger")
        if path.exists():
            require(path.is_file() and not path.stat().st_mode & 0o077, "unsafe-ledger")
            row = json.loads(path.read_bytes())
            require("account" in row, "legacy-allocation")
        else:
            row = None
        yield path, row


def install(base, snapshot):
    """The operator supplies verified limits, usage, other reservations and safety margin."""
    times = ("period_start", "period_end", "observed_at", "valid_until")
    require(
        isinstance(snapshot, dict)
        and set(snapshot)
        == {*times, "tier", "storage_pin", "limit", "used", "other", "margin", "projects"}
        and snapshot["tier"] == "STANDARD"
        and all(type(snapshot[k]) is int and snapshot[k] > 0 for k in times),
        "invalid-snapshot",
    )
    limit, used, other, margin = (quota(snapshot[k]) for k in ("limit", "used", "other", "margin"))
    net = {k: max(0, limit[k] - used[k] - other[k] - margin[k]) for k in UNITS}
    require(isinstance(snapshot["projects"], dict) and snapshot["projects"], "missing-projects")
    projects = {label(k): quota(v) for k, v in snapshot["projects"].items()}
    with edit(base) as (path, old):
        row = dict(
            account=snapshot,
            tier=TIER,
            start=snapshot["observed_at"],
            end=snapshot["valid_until"],
            projects=projects,
            jobs=[],
            manifests={},
            scope=dict(sizes={}, entries={}),
            retained={},
            active=None,
            periods=[],
        )
        check_account(row)
        if old is not None:
            prev = old["account"]
            require(prev["storage_pin"] == snapshot["storage_pin"], "storage-binding")
            if prev == snapshot:
                return dict(updated=False, expires=old["end"])
            require(snapshot["observed_at"] > prev["observed_at"], "stale-snapshot")
            for field in ("jobs", "manifests", "scope", "retained", "active", "periods"):
                row[field] = old[field]
            require(set(old["projects"]) <= set(projects), "missing-projects")
            if prev["period_start"] == snapshot["period_start"]:
                require(prev["period_end"] == snapshot["period_end"], "period-conflict")
                # A delayed billing report must never reimburse already issued requests.
                for k in ("a", "b"):
                    net[k] = min(net[k], old[k])
                    for name, balance in old["projects"].items():
                        projects[name][k] = min(projects[name][k], balance[k])
            else:
                require(snapshot["period_start"] >= prev["period_end"], "period-conflict")
                row["periods"].append(
                    {k: old[k] for k in ("start", "end", "a", "b", "gross_peak", "projects")}
                )
            if old["active"] or old["retained"]:
                require(net["peak"] >= old["gross_peak"], "pending-storage")
                for n in [old["active"], *old["retained"]]:
                    if n:
                        project = row["scope"]["entries"][n]["project"]
                        require(
                            projects[project]["peak"] >= old["projects"][project]["peak"],
                            "pending-storage",
                        )
        held = sum(item["bytes"] for item in row["retained"].values())
        require(net["peak"] >= held, "pending-storage")
        if old is not None:
            require(old["peak"] + held == old["gross_peak"], "invalid-retained")
        row.update(gross_peak=net["peak"], peak=net["peak"] - held, a=net["a"], b=net["b"])
        save(path, row)
        return dict(updated=True, expires=row["end"], remaining=dict(net, peak=row["peak"]))


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate-field")
    return result


def approve(base, raw, digest):
    """The digest comes from the independent approval, never from a URL submitted by a job."""
    require(hashlib.sha256(raw).hexdigest() == digest, "manifest-changed")
    data = json.loads(raw, object_pairs_hook=unique_fields)
    require(
        isinstance(data, dict) and set(data) == {"project", "request", "files"}, "invalid-manifest"
    )
    project, request = label(data["project"]), label(data["request"])
    require(isinstance(data["files"], list) and data["files"], "empty-group")
    with edit(base) as (path, row):
        require(row is not None, "no-free-allocation")
        check_account(row)
        require(project in row["projects"], "not-reserved")
        previous = row["manifests"].get(request)
        if previous:
            require(previous == digest, "request-conflict")
            return dict(imported=0, duplicate=True)
        entries = row["scope"]["entries"]
        for item in data["files"]:
            require(
                isinstance(item, dict)
                and {"url", "size"} <= set(item) <= {"url", "size", "md5", "sha256"}
                and isinstance(item["url"], str)
                and type(item["size"]) is int
                and item["size"] > 0,
                "invalid-entry",
            )
            n = identity(item["url"])
            require(n not in entries, "job-already-bound")
            # Never silently adopt a historical receipt from another identity.
            require(not (base / (n + ".json")).exists(), "prior-job")
            entry = dict(project=project, request=request)
            for field, length in (("md5", 32), ("sha256", 64)):
                if field in item:
                    value = item[field]
                    require(
                        isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value),
                        "invalid-checksum",
                    )
                    entry[field] = value
            entries[n] = entry
            row["scope"]["sizes"][n] = item["size"]
        row["jobs"] = sorted(entries)
        row["manifests"][request] = digest
        save(path, row)
        return dict(imported=len(data["files"]), duplicate=False)


def authorized(row, n, claim):
    """A trusted caller passes the identity of its approved project request."""
    if "account" not in row:
        require(claim is None, "not-reserved")
        return None
    entry = row["scope"]["entries"].get(n)
    require(
        entry
        and claim
        and tuple(claim)
        == (entry["project"], entry["request"], row["manifests"][entry["request"]]),
        "not-reserved",
    )
    return entry


def project_peak(row, name, job):
    entries = row["scope"]["entries"]
    held = sum(
        value["bytes"]
        for n, value in row["retained"].items()
        if n != job and entries[n]["project"] == name
    )
    return row["projects"][name]["peak"] - held
