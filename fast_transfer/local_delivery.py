"""Explicit, auditable delivery of one local job. No implied publication."""

from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import sys

from . import client, local_control, local_copy, local_links, local_report, local_s3, local_ssh
from .intake import InputProblem, MAX_MANIFEST_BYTES, require_accepted
from .local_jobs import acquire, digest, directory, private, read, require, save
from .sources import write_new

FIELDS = {
    "local": {"directory"},
    "nas": {"directory", "mount"},
    "ssh": {"directory", "host"},
    "s3": {"bucket", "prefix", "endpoint", "region"},
    "baidu": {"api", "token_file", "order"},
    "link": {"bucket", "prefix", "endpoint", "region", "ttl", "links_out"},
}
S3_READBACK = ("s3_readback_failed", "s3_readback_mismatch")
UNKNOWN = {
    "ssh_publish_unknown",
    "s3_write_unknown",
    *S3_READBACK,
    "delivery_directory_changed",
    "nas_mount_changed",
    "nas_mount_missing",
    "nas_mount_mismatch",
    "nas_mount_unverifiable",
    "delivery_io_failed",
    "delivery_path_unavailable",
    "delivery_source_changed",
    "invalid_delivery_receipt",
    "delivery_file_changed",
}
HELD = ("checking", "in_progress", "review", "submission_unknown")
COUNTS = ("total", "verified", "existing", "failed")
REVIEW_REASONS = UNKNOWN | {
    "links_output_unknown",
    "link_expired_before_publication",
    "operator_submission_unknown",
}


def add_parser(sub, common):
    p = sub.add_parser(
        "deliver",
        parents=[common],
        help="plan or apply a separate delivery",
        description="Plan offline by default. Applying requires explicit confirmation.",
    )
    p.add_argument("handle", metavar="DIR|@ID")
    p.add_argument(
        "--to",
        choices=[*FIELDS, "cloud"],
        required=True,
        help="cloud selects the configured Baidu operator",
    )
    p.add_argument(
        "--directory", help="existing absolute local/NAS directory or SSH home-relative directory"
    )
    p.add_argument("--mount", type=Path, help="existing absolute NAS mount root")
    p.add_argument("--host", help="trusted SSH host alias")
    p.add_argument("--bucket")
    p.add_argument("--prefix", help="object key prefix, without a trailing slash")
    p.add_argument("--endpoint", help="public HTTPS origin for the object store")
    p.add_argument("--region")
    p.add_argument("--order", help="stable private operator order ID")
    p.add_argument("--api", help="explicitly configured Baidu operator API origin")
    p.add_argument("--token-file", help="private operator token file")
    p.add_argument("--ttl", type=int, help="requested link lifetime in seconds (default 86400)")
    p.add_argument("--links-out", type=Path, help="new private file for signed links")
    p.add_argument("--apply", action="store_true", help="enable destination operations")
    p.add_argument(
        "--after-review", metavar="DELIVERY_ID",
        help="retry a held delivery only after checking the destination (full ID, excludes orders)",
    )
    p.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="confirm delivery, transfer cost and any link exposure",
    )


def _key(args, entry):
    return args.prefix + "/" + entry["name"]


def _destination(job, args):
    kind = "baidu" if args.to == "cloud" else args.to
    supplied = {k for k in set.union(*FIELDS.values()) if getattr(args, k) is not None}
    require(supplied <= FIELDS[kind], "conflicting_destination_options")
    target = {
        k: str(getattr(args, k)) for k in sorted(supplied) if k not in ("token_file", "links_out")
    }
    identity = None
    if kind in ("local", "nas"):
        require(
            args.directory and Path(args.directory).is_absolute(), "absolute_directory_required"
        )
        if kind == "nas":
            require(args.mount and args.mount.is_absolute(), "nas_mount_required")
        dest = Path(args.directory)
        require(
            not dest.resolve().is_relative_to(job.root.resolve()), "delivery_directory_conflict"
        )
        identity = local_copy.validate(dest, mount=args.mount)
        require(
            identity[:2] != (job.root.stat().st_dev, job.root.stat().st_ino),
            "delivery_directory_conflict",
        )
    elif kind == "ssh":
        require(args.host and args.directory, "ssh_target_required")
        local_ssh.validate(args.host, args.directory)
    elif kind in ("s3", "link"):
        require(args.bucket and args.prefix, "object_target_required")
        if kind == "link":
            require(args.links_out and args.endpoint, "links_output_and_endpoint_required")
            parent = args.links_out.parent.resolve(strict=True)
            require(".ft" not in parent.parts, "report_output_conflict")
            require(not parent.is_relative_to(job.root.resolve()), "report_output_conflict")
            require(os.access(parent, os.W_OK | os.X_OK), "report_write_failed")
            if args.ttl is None:
                args.ttl = 86400
            target["ttl"] = str(args.ttl)
        for entry in job.entries:
            key = _key(args, entry)
            if kind == "link":
                local_links.validate(args.bucket, key, args.endpoint, args.region, args.ttl)
            else:
                local_s3.validate(args.bucket, key, args.endpoint, args.region)
                require(entry["size"] <= local_s3.MAX_PUT_BYTES, "s3_single_put_limit")
    else:
        # The service fetches a reviewed manifest. Never send local v2 records,
        # raw paths, verified output files, or unreviewed alternate sources.
        manifest = job.spec["manifest"]
        require(manifest.get("schema_version") == 1, "redistribution_review_required")
        require_accepted(manifest)
        require(
            len(job.entries) <= 50
            and len(json.dumps(manifest, separators=(",", ":")).encode()) <= MAX_MANIFEST_BYTES,
            "operator_order_too_large",
        )
        args.api = args.api or os.getenv("FAST_TRANSFER_API")
        args.token_file = args.token_file or os.getenv("FAST_TRANSFER_TOKEN_FILE")
        require(args.api and args.token_file, "operator_configuration_required")
        args.order = args.order or "ft-" + job.id[:24]
        require(client.valid_id(args.order), "invalid_order_id")
        client.connection(args.api).close()  # parse only; HTTPConnection is lazy
        target.update(api=args.api, order=args.order)
    # Equivalent spellings and link options must not turn a held destination
    # into a fresh one. Keep an exact legacy ID when upgrading an existing job.
    legacy = digest([job.id, kind, target])
    if kind in ("local", "nas"):
        target["directory"] = str(dest)
    if kind == "ssh":
        target["host"] = args.host.lower()
    target.pop("ttl", None)
    for field in ("api", "endpoint"):
        if field in target:
            origin = target[field].rstrip("/").lower()
            default = ":443" if origin.startswith("https://") else ":80"
            target[field] = origin.removesuffix(default)
    reference = digest([job.id, kind, target])
    if legacy != reference and os.path.lexists(_path(job, legacy)):
        require(not os.path.lexists(_path(job, reference)), "invalid_delivery_record")
        reference = legacy
    return kind, reference, identity


def _authorize(args, kind, job, size, display):
    if not args.apply:
        return False
    if args.yes:
        return True
    if not display.json and sys.stdin.isatty() and sys.stdout.isatty():
        amount = size(sum(entry["size"] for entry in job.entries))
        try:
            answer = input(
                f"Apply {kind} delivery of {amount}, including any costs and sharing? [y/N] "
            )
        except EOFError:
            answer = ""
        if answer.lower() in ("yes", "y"):
            return True
    raise InputProblem("delivery_confirmation_required", "manual_review")


@contextmanager
def _verified(job):
    # Keep an exclusive worker lock, but do not block read-only progress snapshots.
    with directory(job.root) as root, directory(job.parts) as worker:
        with job.locked() as state:
            require(acquire(worker), "job_busy")
            require(state["state"] == "complete", "verified_job_required")
            receipts = state["results"]
        checks = []
        for entry, saved in zip(job.entries, receipts):
            result, stamp = local_report._check_file(root, entry, saved)
            require(stamp and result.get("phase") == "verified", "delivery_source_changed")
            checks.append((result, stamp))
        for entry, (_, stamp) in zip(job.entries, checks):
            info = os.stat(entry["name"], dir_fd=root, follow_symlinks=False)
            require(local_report._stamp(info) == stamp, "delivery_source_changed")
        require(os.path.samestat(os.fstat(root), job.root.lstat()), "job_identity_changed")
        yield root, checks


def _apply_file(args, kind, entry, hashes, stream, identity):
    if kind in ("local", "nas"):
        return local_copy.upload(
            stream,
            entry,
            hashes,
            directory=Path(args.directory),
            mount=args.mount,
            identity=identity,
        )
    if kind == "ssh":
        return local_ssh.upload(stream, entry, hashes, host=args.host, directory=args.directory)
    params = dict(
        bucket=args.bucket, key=_key(args, entry), endpoint=args.endpoint, region=args.region
    )
    if kind == "link":
        return local_links.issue(entry, hashes, **params, ttl=args.ttl)
    return local_s3.upload(stream, entry, hashes, **params)


def _operator(args, job, result, path, previous):
    if previous is not None:
        require(previous.get("order_id") == args.order, "invalid_delivery_record")
        require(previous["status"] in ("queued", "already_queued"), "operator_submission_unknown")
        result.update(status="already_queued", order_id=args.order, delivered=False)
        return
    client.read_token(args.token_file)
    result.update(status="submission_unknown", order_id=args.order, delivered=False)
    save(path, result)
    try:
        reply = client.request(args.api, args.token_file, args.order, job.spec["manifest"])
        require(
            reply.get("status") in ("queued", "already_queued")
            and reply.get("request_id") == args.order,
            "invalid_api_response",
        )
    except (InputProblem, OSError, http.client.HTTPException) as exc:
        result["reason"] = (
            exc.code if isinstance(exc, InputProblem) else "operator_submission_unknown"
        )
        # These responses are definitive rejections. Correcting settings and
        # retrying the same idempotent order is safe. Ambiguous writes stay held.
        if result["reason"] in ("unauthorized", "forbidden", "order_invalid", "order_conflict"):
            result["status"] = "rejected"
            path.unlink()
        else:
            save(path, result)
        return
    result["status"] = reply["status"]
    save(path, result)


def _apply(job, args, result, identity, previous):
    kind = result["destination"]
    path = _path(job, result["delivery_id"])
    links = []
    with _verified(job) as (root, checks):
        # A second process could have changed this receipt during confirmation
        # or source verification. Check again under the exclusive worker lock.
        require(_record(job, path, kind) == previous, "delivery_record_changed")
        if kind == "baidu":
            _operator(args, job, result, path, previous)
            return
        history = previous.get("review_history", []) if previous else []
        if args.after_review is not None:
            history = [*history, _snapshot(previous)]
        if history:
            result["review_history"] = history
        result["status"] = "checking"
        save(path, result)
        for index, (entry, (hashes, stamp)) in enumerate(zip(job.entries, checks)):
            current = dict(index=index, status="pending")
            result["files"].append(current)
            result["status"] = "in_progress"
            save(path, result)
            try:
                fd = os.open(
                    entry["name"], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root
                )
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(fd)
                    private(info)
                    require(local_report._stamp(info) == stamp, "delivery_source_changed")
                    reply = _apply_file(args, kind, entry, hashes, stream, identity)
                    require(
                        local_report._stamp(os.fstat(fd)) == stamp
                        and local_report._stamp(
                            os.stat(entry["name"], dir_fd=root, follow_symlinks=False)
                        )
                        == stamp,
                        "delivery_source_changed",
                    )
                if kind == "link":
                    require(
                        reply.get("status") == "issued"
                        and isinstance(reply.get("url"), str)
                        and reply["url"].startswith("https://")
                        and isinstance(reply.get("expires_at"), str),
                        "invalid_link_receipt",
                    )
                    links.append(
                        dict(
                            name=entry["name"],
                            size=entry["size"],
                            sha256=hashes["sha256"],
                            url=reply["url"],
                            expires_at=reply["expires_at"],
                            version_bound=reply.get("version_bound") is True,
                        )
                    )
                    current.update(
                        status="issued",
                        expires_at=reply["expires_at"],
                        version_bound=reply.get("version_bound") is True,
                    )
                else:
                    require(
                        reply.get("status") == "verified"
                        and reply.get("sha256") == hashes["sha256"]
                        and reply.get("bytes") == entry["size"]
                        and type(reply.get("existing")) is bool,
                        "invalid_delivery_receipt",
                    )
                    current.update(status="verified", existing=reply["existing"])
                    result["existing"] += int(reply["existing"])
                result["verified"] += 1
            except (InputProblem, OSError, http.client.HTTPException) as exc:
                reason = exc.code if isinstance(exc, InputProblem) else "delivery_io_failed"
                current.update(status="unknown" if reason in UNKNOWN else "failed", reason=reason)
                result["failed"] += 1
                save(path, result)
                if reason in UNKNOWN or reason in (
                    "delivery_source_changed",
                    "invalid_delivery_receipt",
                    "disk_budget_exceeded",
                    "s3_sdk_unavailable",
                    "s3_sdk_unsupported",
                    "s3_client_unavailable",
                    "delivery_io_failed",
                    "nas_mount_unverifiable",
                ):
                    break
            save(path, result)
        if result["failed"]:
            result["status"] = "partial" if result["verified"] else "failed"
            if any(row["status"] == "unknown" for row in result["files"]):
                result["status"] = "review"
        elif kind == "link":
            try:
                now = datetime.now(timezone.utc)
                valid = all(
                    datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00")) > now
                    for item in links
                )
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                result.update(status="review", reason="link_expired_before_publication")
                save(path, result)
                return
            try:
                write_new(
                    args.links_out, json.dumps(dict(schema_version=1, files=links), indent=2) + "\n"
                )
            except (OSError, InputProblem):
                result.update(status="review", reason="links_output_unknown")
                save(path, result)
                return
            result.update(status="links_issued", links_written=len(links))
        else:
            result["status"] = "verified"
        save(path, result)


def _path(job, reference):
    return job.meta / ("delivery-" + reference + ".json")


def _valid_counts(record, total):
    return (
        isinstance(record, dict)
        and record.get("total") == total
        and all(type(record.get(k)) is int and 0 <= record[k] <= total for k in COUNTS)
    )


def _valid_review(row, total):
    return (
        _valid_counts(row, total)
        and row.keys() <= {*COUNTS, "status", "index", "reason"}
        and (
            row.get("status") in HELD
            or row.get("status") in ("partial", "failed") and row.get("reason") in S3_READBACK
        )
        and ("index" not in row or type(row["index"]) is int and 0 <= row["index"] < total)
        and ("reason" not in row or isinstance(row["reason"], str) and row["reason"] in REVIEW_REASONS)
    )


def _record(job, path, kind=None):
    try:
        current = read(path)
    except FileNotFoundError:
        return None
    total = len(job.entries)
    require(
        _valid_counts(current, total)
        and current.get("job_id") == job.id
        and current.get("delivery_id") == path.stem[9:]
        and current.get("destination") in tuple(FIELDS)
        and (kind is None or current["destination"] == kind)
        and current.get("status") in (
            *HELD, "partial", "failed", "verified", "links_issued", "queued", "already_queued"
        )
        and isinstance(current.get("review_history", []), list)
        and all(_valid_review(item, total) for item in current.get("review_history", []))
        and isinstance(current.get("files", []), list)
        and len(current.get("files", [])) <= total,
        "invalid_delivery_record",
    )
    for index, row in enumerate(current.get("files", [])):
        require(
            isinstance(row, dict)
            and type(row.get("index")) is int
            and row["index"] == index
            and (row.get("status") in ("verified", "issued", "failed")
                 or current["status"] in HELD and row.get("status") in ("unknown", "pending")),
            "invalid_delivery_record",
        )
    return current


def _held(record):
    # Older clients counted failed post-PUT readbacks as ordinary failures
    # and could then proceed to another object. Preserve the original status.
    return record["status"] in HELD or (
        record["status"] in ("partial", "failed")
        and any(row.get("reason") in S3_READBACK for row in record.get("files", []))
    )


def _snapshot(record):
    # Never copy a raw receipt, path, URL, provider error or arbitrary metadata
    # into history. The index maps to the original manifest and local report.
    summary = {k: record[k] for k in ("status", *COUNTS)}
    reason = record.get("reason")
    for row in record.get("files", []):
        code = row.get("reason")
        if row["status"] in ("pending", "unknown") or isinstance(code, str) and code in UNKNOWN:
            summary["index"] = row["index"]
            reason = code
            break
    if isinstance(reason, str) and reason in REVIEW_REASONS:
        summary["reason"] = reason
    return summary


def receipts(job):
    """Only project non-sensitive totals, never a remote address or signed link."""
    rows = []
    with directory(job.meta):
        for path in sorted(job.meta.glob("delivery-*.json")):
            if not re.fullmatch(r"delivery-[0-9a-f]{64}\.json", path.name):
                continue
            current = _record(job, path)
            if current is None:
                continue
            row = {k: current[k] for k in ("delivery_id", "destination", "status", *COUNTS)}
            if _held(current):
                row["review"] = _snapshot(current)
            if current.get("review_history"):
                row["review_history"] = current["review_history"]
            rows.append(row)
    return dict(schema_version=1, job_id=job.id, deliveries=rows)


def _show_review(row):
    review = row["review"]
    print(f"   Delivery ID  {row['delivery_id']}")
    if row["destination"] == "baidu":
        print("   Check the original order with status ORDER_ID. Do not resubmit.")
        return
    detail = f"   Last saved  {review['status']}    {review['verified']}/{review['total']} verified"
    if "index" in review:
        detail += f"    file #{review['index'] + 1}"
    print(detail)
    if "reason" in review:
        print("   " + review["reason"])
    print("   Confirm the previous command has stopped. Check the destination and local report.")
    print("   Only if another attempt is needed, add --after-review DELIVERY_ID to --apply.")


def command(args, display, size):
    job = local_control.resolve(args.handle)
    if args.command == "local":
        data = receipts(job)
        if display.json:
            print(json.dumps(data))
        else:
            print(display.title(f"Delivery records  /  {len(data['deliveries'])}"))
            for summary in data["deliveries"]:
                print(
                    f"   {summary['destination']:<8} {summary['status']:<20} {summary['verified']}/{summary['total']} verified"
                )
                if summary.get("review"):
                    _show_review(summary)
                if summary.get("review_history"):
                    print(f"   Prior reviews  {len(summary['review_history'])}    Details in --json")
        return 0
    kind, reference, identity = _destination(job, args)
    require(args.apply or (not args.yes and args.after_review is None), "apply_required")
    previous = _record(job, _path(job, reference), kind)
    held = previous is not None and _held(previous)
    if args.after_review is not None:
        require(kind != "baidu", "operator_review_not_allowed")
        require(held and args.after_review == reference, "delivery_review_mismatch")
    if kind == "link" and (not held or args.after_review is not None):
        require(not os.path.lexists(args.links_out), "report_output_exists")
    source = job.control("status")
    result = dict(
        schema_version=1,
        job_id=job.id,
        delivery_id=reference,
        destination=kind,
        status="planned",
        source_state=source["state"],
        total=source["total"],
        total_bytes=source["total_bytes"],
        files=[],
        verified=0,
        failed=0,
        existing=0,
        recipient_confirmed=False,
    )
    if kind == "baidu":
        result.update(order_id=args.order, mode="operator_fetch")
    if kind == "link":
        result.update(ttl=args.ttl, links_written=0)
    if held and args.after_review is None:
        result["review"] = _snapshot(previous)
        if args.apply:
            result.update(
                status="manual_review",
                reason="operator_submission_unknown" if kind == "baidu" else "delivery_review_required",
            )
    elif _authorize(args, kind, job, size, display):
        _apply(job, args, result, identity, previous)
        if result["status"] in HELD:
            result["review"] = _snapshot(result)
    if not args.apply and source["state"] != "complete":
        result["next_local_action"] = {
            "ready": "run", "paused": "resume", "interrupted": "resume",
            "failed": "retry", "partial": "retry",
        }.get(source["state"], "status")
    if display.json:
        print(json.dumps(result), flush=True)
    else:
        print(display.title(f"{kind.upper()}  /  {result['status'].upper()}"))
        source_label = "not started" if source["state"] == "ready" else source["state"]
        print(
            f"   {result['total']} files    {size(result['total_bytes'])}    Source {source_label}"
        )
        if kind == "baidu":
            print(f"   Operator order  {args.order}")
        if "review" in result:
            _show_review(result)
        elif "next_local_action" in result:
            handle = args.handle if args.handle.startswith("@") else "@" + job.id[:12]
            print("   No delivery started. Complete the local job first.")
            print(f"   Next  {display.program} local {result['next_local_action']} {handle}")
        elif result["status"] == "planned":
            print(
                "   No delivery started. Review the target, costs and sharing before --apply --yes."
            )
        elif kind == "baidu":
            print(f"   Check status {args.order}. Queuing does not confirm delivery.")
        elif kind == "link":
            print(f"   {result['links_written']} links written. Keep the output file private.")
        elif kind != "baidu":
            print(
                f"   {result['verified']} verified    {result['existing']} already present    {result['failed']} failed"
            )
        shown = result.get("review", {}).get("reason")
        if result.get("reason") and result["reason"] != shown:
            print("   " + result["reason"])
        for row in result["files"]:
            if row.get("reason") and row["reason"] != shown:
                print(f"   #{row['index'] + 1}  {row['reason']}")
    return (
        0
        if result["status"] in ("planned", "verified", "links_issued", "queued", "already_queued")
        else 2
    )
