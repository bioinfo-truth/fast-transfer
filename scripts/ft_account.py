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
OPERATIONS = ("a", "b")
UNITS = ("peak", *OPERATIONS)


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


def check_binding(row):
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


def approved_limits(snapshot):
    limit, other, margin = (quota(snapshot.get(k)) for k in ("limit", "other", "margin"))
    quota(snapshot.get("used"))
    return {k: max(0, limit[k] - other[k] - margin[k]) for k in UNITS}


def operation_usage(row):
    """Recover the accounted usage floor from the last approval and live debits.

    Each basis is usage plus remaining at approval time. Every debit decreases
    only remaining, including timer inventory and requests with lost replies.
    A larger approved cap cannot be mistaken for additional consumption.
    """
    snapshot = row["account"]
    limits = approved_limits(snapshot)
    projects = snapshot["projects"]
    require(
        set(projects) == set(row["projects"])
        and row["gross_peak"] == max(0, limits["peak"] - snapshot["used"]["peak"])
        and all(
            quota(row["projects"][name])["peak"] == quota(cap)["peak"]
            for name, cap in projects.items()
        ),
        "invalid-allocation",
    )
    if "operation_basis" in row:
        basis = row["operation_basis"]
        require(
            isinstance(basis, dict)
            and set(basis) == {"account", "projects"}
            and isinstance(basis["projects"], dict)
            and set(basis["projects"]) == set(projects),
            "invalid-operation-basis",
        )
    else:
        # Pre-upgrade account ledgers have the last approved limits and live
        # balances only. Preserve the spend implied by those two records.
        basis = dict(
            account={k: max(limits[k], snapshot["used"][k]) for k in OPERATIONS}, projects=projects
        )

    def usage(balance, cap, initial, reported):
        require(isinstance(initial, dict), "invalid-operation-basis")
        result = {}
        for k in OPERATIONS:
            left, origin = balance.get(k), initial.get(k)
            require(
                type(left) is int
                and left >= 0
                and type(origin) is int
                and origin - left >= reported.get(k, 0)
                and (not left or origin <= cap[k]),
                "invalid-operation-basis",
            )
            result[k] = origin - left
        return result

    return dict(
        account=usage(row, limits, basis["account"], snapshot["used"]),
        projects={
            name: usage(row["projects"][name], cap, basis["projects"][name], {})
            for name, cap in projects.items()
        },
    )


def check_account(row):
    check_binding(row)
    operation_usage(row)


def apply_operation_limits(row, limits, previous=None):
    """Cap this period's remaining requests by both prior credit and revised limits."""
    snapshot = row["account"]
    prior = operation_usage(previous) if previous is not None else dict(account={}, projects={})

    def apply(balance, cap, reported, floor, old_balance):
        basis = {}
        for k in OPERATIONS:
            used = max(reported.get(k, 0), floor.get(k, 0))
            left = max(0, cap[k] - used)
            if old_balance is not None:
                left = min(left, old_balance[k])
            balance[k] = left
            basis[k] = used + left
        return basis

    row["operation_basis"] = dict(
        account=apply(row, limits, snapshot["used"], prior["account"], previous),
        projects={
            name: apply(
                balance,
                snapshot["projects"][name],
                {},
                prior["projects"].get(name, {}),
                previous["projects"].get(name) if previous is not None else None,
            )
            for name, balance in row["projects"].items()
        },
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
    limits = approved_limits(snapshot)
    peak = max(0, limits["peak"] - snapshot["used"]["peak"])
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
        check_binding(row)
        same_period = None
        if old is not None:
            prev = old["account"]
            require(prev["storage_pin"] == snapshot["storage_pin"], "storage-binding")
            if prev == snapshot:
                check_account(old)
                return dict(updated=False, expires=old["end"])
            require(snapshot["observed_at"] > prev["observed_at"], "stale-snapshot")
            for field in ("jobs", "manifests", "scope", "retained", "active", "periods"):
                row[field] = old[field]
            if old.get("active") and "window_nonce" in old:
                row["window_nonce"] = old["window_nonce"]
                if "precreate" in old:
                    row["precreate"] = old["precreate"]
            require(set(old["projects"]) <= set(projects), "missing-projects")
            if prev["period_start"] == snapshot["period_start"]:
                require(prev["period_end"] == snapshot["period_end"], "period-conflict")
                same_period = old
            else:
                require(snapshot["period_start"] >= prev["period_end"], "period-conflict")
                archived = {k: old[k] for k in ("start", "end", "a", "b", "gross_peak", "projects")}
                archived.update(
                    period_start=prev["period_start"],
                    period_end=prev["period_end"],
                    operation_usage=operation_usage(old),
                )
                row["periods"].append(archived)
            if old["active"] or old["retained"]:
                require(peak >= old["gross_peak"], "pending-storage")
                for n in [old["active"], *old["retained"]]:
                    if n:
                        project = row["scope"]["entries"][n]["project"]
                        require(
                            projects[project]["peak"] >= old["projects"][project]["peak"],
                            "pending-storage",
                        )
        held = sum(item["bytes"] for item in row["retained"].values())
        require(peak >= held, "pending-storage")
        if old is not None:
            require(old["peak"] + held == old["gross_peak"], "invalid-retained")
        row.update(gross_peak=peak, peak=peak - held)
        apply_operation_limits(row, limits, same_period)
        save(path, row)
        return dict(updated=True, expires=row["end"], remaining={k: row[k] for k in UNITS})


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
