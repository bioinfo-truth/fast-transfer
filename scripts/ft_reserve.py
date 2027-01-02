"""Operator only. Bind a fresh, independently confirmed Standard allowance to specific URLs."""

import argparse
import os
import time
import sys
import fcntl
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
from ft_public_worker import identity, require
from ft_dynamic import B, plan


def reserve(urls, byte_months, a, b, seconds, owner=False, *, scope=None):
    jobs = sorted(set(map(identity, urls)))
    now = int(time.time())
    stop = now + seconds
    require(
        jobs
        and all(type(v) is int and v > 0 for v in (byte_months, a, b, seconds))
        and seconds > 1800,
        "invalid-allocation",
    )
    require(time.gmtime(now)[:2] == time.gmtime(stop - 1)[:2], "renew-month")
    # Even if one window is retained for the full billing period, stay below the grant.
    peak = byte_months * 96 // 100
    plan(1, peak, peak)
    B.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(
        B.resolve() == B and B.stat().st_uid == os.getuid() and not B.stat().st_mode & 0o077,
        "unsafe-ledger",
    )
    with (B / "window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (B / "allowance.json").open("x") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(
                dict(
                    scope=scope,
                    start=now,
                    end=stop,
                    jobs=jobs,
                    biome_owner=jobs if owner else [],
                    tier="STANDARD",
                    peak=peak,
                    a=a,
                    b=b,
                ),
                out,
            )
            out.flush()
            os.fsync(out.fileno())
    return dict(jobs=jobs, peak=peak, expires=stop)


def reserve_groups(groups, byte_months, a, b, seconds):
    """One operator-approved snapshot. Access is limited to exact manifest entries."""
    import hashlib

    jobs = {}
    inventory = {}
    need_a = need_b = 0
    for group, entries in groups.items():
        require(group and entries, "empty-group")
        rows = {}
        for url, size in entries:
            n = identity(url)
            require(type(size) is int and size > 0 and n not in jobs, "invalid-entry")
            rows[n] = jobs[n] = size
            spec = plan(size, byte_months, byte_months * 96 // 100)
            need_a += spec["a"]
            need_b += spec["b"]
        inventory[group] = dict(
            count=len(rows),
            sha256=hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
        )
    require(need_a <= a and need_b <= b, "pool-too-small")
    return reserve(
        [u for entries in groups.values() for u, _ in entries],
        byte_months,
        a,
        b,
        seconds,
        scope=dict(groups=inventory, sizes=jobs, estimated=[need_a, need_b]),
    )


def renew(*, previous_end, byte_months, a, b, seconds):
    """Carry forward an existing grant with a separately approved new month's limits.

    The operator supplies a net allowance after external reservations. A new
    month is never inferred from a clock change, a retry or a lost receipt.
    """
    from ft_public_worker import save

    require(
        all(type(v) is int and v > 0 for v in (previous_end, byte_months, a, b, seconds))
        and seconds > 1800,
        "invalid-allocation",
    )
    path = B / "allowance.json"
    with (B / "window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(
            B.resolve() == B
            and B.stat().st_uid == os.getuid()
            and not B.stat().st_mode & 0o077
            and not path.is_symlink()
            and path.is_file()
            and not path.stat().st_mode & 0o077,
            "unsafe-ledger",
        )
        old = json.loads(path.read_bytes())
        now = int(time.time())
        end = now + seconds
        require(
            old["tier"] == "STANDARD" and old["end"] == previous_end and now >= previous_end,
            "stale-renewal",
        )
        require(
            time.gmtime(previous_end - 1)[:2] < time.gmtime(now)[:2] == time.gmtime(end - 1)[:2],
            "renew-month",
        )
        peak = byte_months * 96 // 100
        plan(1, peak, peak)
        # An interrupted run may still have a live MPU or a completed object.
        # Keep the reservation and refuse to shrink its last approved bound.
        if old.get("active") or old.get("retained"):
            require(peak >= old.get("gross_peak", old["peak"]), "pending-storage")
        old.setdefault("periods", []).append(
            {k: old[k] for k in ("start", "end", "peak", "a", "b")}
        )
        held = sum(row["bytes"] for row in old.get("retained", {}).values())
        require(old["peak"] + held == old.get("gross_peak", old["peak"]), "invalid-retained")
        old.update(start=now, end=end, gross_peak=peak, peak=peak - held, a=a, b=b)
        save(path, old)
    return dict(count=len(old["jobs"]), peak=peak, expires=end)


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("urls", nargs="*")
    p.add_argument(
        "--renew-from",
        type=int,
        metavar="PREVIOUS_END",
        help="renew the same approved scope with fresh monthly limits",
    )
    for k in ("byte-months", "a", "b", "seconds"):
        p.add_argument("--" + k, type=int)
    p.add_argument("--biome-owner", action="store_true")
    p.add_argument("--snapshot", type=Path, help="approved account allowance file")
    p.add_argument("--manifest", type=Path, help="approved request JSON file")
    p.add_argument("--manifest-sha256", help="digest supplied by the approving service")
    args = p.parse_args()
    limits = (args.byte_months, args.a, args.b, args.seconds)
    if args.snapshot or args.manifest or args.manifest_sha256:
        import ft_account
        from ft_public_worker import InputProblem

        if (
            args.urls
            or args.biome_owner
            or args.renew_from is not None
            or any(x is not None for x in limits)
            or bool(args.snapshot) == bool(args.manifest)
            or bool(args.manifest) != (args.manifest_sha256 is not None)
        ):
            p.error("use --snapshot FILE or --manifest FILE --manifest-sha256 DIGEST")
        try:
            if args.snapshot:
                doc = json.loads(
                    args.snapshot.read_bytes(), object_pairs_hook=ft_account.unique_fields
                )
                result = ft_account.install(B, doc)
            else:
                result = ft_account.approve(B, args.manifest.read_bytes(), args.manifest_sha256)
        except BlockingIOError:
            print(json.dumps(dict(error="reservation-busy")))
            sys.exit(75)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(
                json.dumps(
                    dict(error=exc.code if isinstance(exc, InputProblem) else "invalid-input")
                )
            )
            sys.exit(1)
    elif any(x is None for x in limits):
        p.error("legacy reservation needs --byte-months, --a, --b and --seconds")
    elif args.renew_from is not None:
        if args.urls or args.biome_owner:
            p.error("renewal cannot change the authorized jobs")
        result = renew(
            previous_end=args.renew_from,
            byte_months=args.byte_months,
            a=args.a,
            b=args.b,
            seconds=args.seconds,
        )
    else:
        result = reserve(
            args.urls, args.byte_months, args.a, args.b, args.seconds, args.biome_owner
        )
    print(json.dumps(result))
