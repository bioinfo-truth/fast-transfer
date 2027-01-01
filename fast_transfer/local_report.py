"""Read-only inspection of local jobs and portable per-file handoff reports."""

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .local_jobs import InputProblem, acquire, digest, directory, private, require, view


FILE_METADATA = ("run_accession", "study_accession", "sample_accession", "file_type")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _check_file(root, entry, previous):
    """Check just the named output. Never inspect partials or invoke a downloader."""
    name = entry["name"]
    try:
        info = os.stat(name, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        return dict(phase="failed", reason="local_file_missing"), None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_local_file")
    private(info)
    if info.st_size != entry["size"]:
        return dict(phase="failed", reason="local_file_conflict", mismatch=["size"]), None

    stamp = _stamp(info)
    md5, sha = hashlib.md5(usedforsecurity=False), hashlib.sha256()
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
    try:
        require(_stamp(os.fstat(fd)) == stamp, "local_file_changed")
        remaining = info.st_size
        while remaining:
            block = os.read(fd, min(remaining, 1024**2))
            require(block, "local_file_changed")
            remaining -= len(block)
            md5.update(block)
            sha.update(block)
        require(_stamp(os.fstat(fd)) == stamp, "local_file_changed")
    finally:
        os.close(fd)

    hashes = dict(md5=md5.hexdigest(), sha256=sha.hexdigest())
    require(any(key in entry for key in hashes), "source_checksum_required")
    mismatch = [
        f"{basis}_{key}"
        for basis, expected in (("source", entry), ("recorded", previous))
        for key, value in hashes.items()
        if key in expected and expected[key].lower() != value
    ]
    if mismatch:
        return dict(phase="failed", reason="local_file_conflict", mismatch=mismatch), None
    return dict(phase="verified", **hashes), stamp


def _check_all(root, entries, previous):
    checks, stamps = [], []
    for entry, receipt in zip(entries, previous):
        try:
            check, stamp = _check_file(root, entry, receipt)
        except InputProblem as exc:
            check, stamp = dict(phase="failed", reason=exc.code), None
        except OSError:
            check, stamp = dict(phase="failed", reason="local_read_failed"), None
        checks.append(check)
        stamps.append(stamp)

    # A user can move or replace an early file while a later one is being hashed.
    for i, stamp in enumerate(stamps):
        if stamp is not None:
            try:
                info = os.stat(entries[i]["name"], dir_fd=root, follow_symlinks=False)
                if _stamp(info) == stamp:
                    continue
            except OSError:
                pass
            checks[i] = dict(phase="failed", reason="local_file_changed")
    return checks


def source_metadata(entry):
    """Project a small allowlist shared by local reports and catalog previews."""
    # Version is free text. Keep URLs and absolute paths out of the public columns.
    value = entry["source"]["version"]
    if re.search(r"://|www\.|^\s*(?:[/\\]|[a-z]:[/\\])", value, re.IGNORECASE):
        value = "[redacted]"
    metadata = dict(
        source_version=value,
        source_checksums={k: entry[k].lower() for k in ("md5", "sha256") if k in entry},
    )
    origin = entry["source"].get("checksum_origin", "reviewed_manifest")
    if origin in ("reviewed_manifest", "provided", "ena_file_report", "https_head"):
        metadata["checksum_origin"] = origin
    for key in FILE_METADATA:
        label = entry["source"].get(key)
        if isinstance(label, str) and IDENTIFIER.fullmatch(label):
            metadata[key] = label
    return metadata


def _provenance(spec):
    origin = spec.get("provenance") or {}
    kind = origin.get("kind")
    if kind not in ("catalog", "ena", "https", "manifest", "demo"):
        return {}
    public = {"kind": kind}
    accession = origin.get("accession")
    if isinstance(accession, str):
        if kind == "catalog" and re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}@[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", accession
        ):
            public["accession"] = accession
        if kind == "ena" and IDENTIFIER.fullmatch(accession):
            public["accession"] = accession
    timestamp = origin.get("retrieved_at")
    if isinstance(timestamp, str) and re.fullmatch(r"[0-9T:.+-]{19,40}Z?", timestamp):
        public["retrieved_at"] = timestamp
    return public


def _result(job, snapshot, checks=None):
    rows = []
    for i, (entry, saved) in enumerate(zip(job.entries, snapshot["files"])):
        result = checks[i] if checks is not None else saved
        row = dict(
            index=i,
            name=entry["name"],
            path=entry["name"],
            size=entry["size"],
            recorded_phase=saved["phase"],
            phase=result["phase"],
            **source_metadata(entry),
        )
        if "transfer" in saved:
            row["transfer"] = saved["transfer"]
        if "reason" in saved:
            row["recorded_reason"] = saved["reason"]
        for key in ("md5", "sha256", "reason", "mismatch"):
            if key in result:
                row[key] = result[key]
        rows.append(row)
    verified = [r for r in rows if r["phase"] == "verified"]
    state = snapshot["state"]
    if checks is not None:
        state = "complete" if len(verified) == len(rows) else "partial" if verified else "failed"
    return dict(
        schema_version=1,
        mode="verify" if checks is not None else "report",
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        job_id=job.id,
        manifest_sha256=digest(job.spec["manifest"]),
        provenance=_provenance(job.spec),
        recorded_state=snapshot["state"],
        state=state,
        total=len(rows),
        completed=len(verified),
        failed=sum(r["phase"] == "failed" for r in rows),
        total_bytes=sum(r["size"] for r in rows),
        verified_bytes=sum(r["size"] for r in verified),
        files=rows,
    )


def report(job):
    """Describe the most recent job record, without opening any output file."""
    return _result(job, job.control("status"))


def verify(job):
    """Return a fresh local checksum report without updating the job or its files."""
    with directory(job.root) as root, directory(job.parts) as worker:
        with job.locked() as record:
            require(acquire(worker), "job_busy")
            # Matching Job.control("status"): a vanished worker can leave an active state.
            if record["state"] in ("running", "pausing", "cancelling"):
                state = "cancel_pending" if record["state"] == "cancelling" else "interrupted"
                record = dict(record, state=state)
            snapshot = view(job.entries, record)
            # Keep the last successful digests even if the latest retry failed.
            receipts = record.get("receipts")
            previous = [
                receipts[i] if receipts and receipts[i] else row
                for i, row in enumerate(snapshot["files"])
            ]
        checks = _check_all(root, job.entries, previous)
        require(os.path.samestat(os.fstat(root), job.root.lstat()), "job_identity_changed")
        return _result(job, snapshot, checks)


def _text(value):
    # One physical TSV line per file, even for a directory with control characters.
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(value))


def _cell(value):
    text = _text(value)
    if text.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + text
    return text


def _tsv(data):
    stream = io.StringIO()
    writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
    summary = (
        "schema_version",
        "job_id",
        "mode",
        "generated_at",
        "recorded_state",
        "state",
        "manifest_sha256",
    )
    origin = ("kind", "accession", "retrieved_at")
    columns = (
        "index",
        "name",
        "path",
        "size",
        "source_version",
        "checksum_origin",
        "source_md5",
        "source_sha256",
        *FILE_METADATA,
        "recorded_phase",
        "recorded_reason",
        "phase",
        "reason",
        "mismatch",
        "md5",
        "sha256",
    )
    # Keep existing table layouts unchanged. A filtered worklist also carries the
    # batch-wide counts so pending entries cannot be mistaken for failed ones.
    totals = ()
    if data.get("problems_only"):
        totals = ("total", "completed", "failed", "total_bytes", "verified_bytes")
    writer.writerow(summary + origin + columns + totals)
    header = [data[k] for k in summary] + [_cell(data["provenance"].get(k, "")) for k in origin]
    counts = [data[k] for k in totals]
    for row in data["files"]:
        values = dict(row, mismatch=",".join(row.get("mismatch", [])))
        values.update({"source_" + k: v for k, v in row["source_checksums"].items()})
        writer.writerow(header + [_cell(values.get(k, "")) for k in columns] + counts)
    return stream.getvalue()


def _export(job, destination, text):
    """Publish an owner-only file atomically without replacing any existing name."""
    try:
        parent = destination.parent.resolve(strict=True)
        if ".ft" in parent.parts or (
            parent == job.root.resolve(strict=True)
            and destination.name.casefold() in {e["name"].casefold() for e in job.entries}
        ):
            raise InputProblem("report_output_conflict")
        with tempfile.NamedTemporaryFile(dir=parent) as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
            os.link(stream.name, parent / destination.name)
    except FileExistsError:
        raise InputProblem("report_output_exists") from None
    except OSError:
        raise InputProblem("report_write_failed", "manual_review") from None


def add_parser(commands, common):
    for action, help_text in [
        ("verify", "recheck local files offline without changing the job"),
        ("report", "show the last recorded results without rechecking files"),
    ]:
        parser = commands.add_parser(
            action, parents=[common], help=help_text, description=help_text
        )
        parser.add_argument("handle", metavar="DIR|@ID")
        parser.add_argument(
            "-o",
            "--output",
            type=Path,
            metavar="FILE",
            help="write a new private report (.tsv selects TSV, otherwise JSON)",
        )
        parser.add_argument("--format", choices=("json", "tsv"), help="file or stdout format")
        parser.add_argument(
            "--absolute-paths", action="store_true", help="include private absolute file paths"
        )
        filters = parser.add_mutually_exclusive_group()
        filters.add_argument(
            "--failed-only", action="store_true", help="list only failures, keep whole-job totals"
        )
        filters.add_argument(
            "--problems-only",
            action="store_true",
            help=(
                "list files that fail this offline check, keep whole-job totals"
                if action == "verify"
                else "list pending, active and failed files, keep whole-job totals"
            ),
        )


def command(args, display, size):
    from .local_control import resolve

    if display.json and args.format == "tsv" and not args.output:
        raise InputProblem("report_format_conflict")
    job = resolve(args.handle)
    fresh = args.action == "verify"
    data = verify(job) if fresh else report(job)
    if args.failed_only:
        data["files"] = [r for r in data["files"] if r["phase"] == "failed"]
        data["failed_only"] = True
    elif getattr(args, "problems_only", False):
        data["files"] = [r for r in data["files"] if r["phase"] != "verified"]
        data["problems_only"] = True
    if args.absolute_paths:
        root = job.root.resolve(strict=True)
        for row in data["files"]:
            row["path"] = str(root / row["name"])

    if args.output:
        fmt = args.format or ("tsv" if args.output.suffix.lower() == ".tsv" else "json")
        text = _tsv(data) if fmt == "tsv" else json.dumps(data) + "\n"
        _export(job, args.output, text)
    if display.json or (not args.output and args.format == "json"):
        print(json.dumps(data), flush=True)
    elif not args.output and args.format == "tsv":
        print(_tsv(data), end="", flush=True)
    else:
        label = "Offline verification" if fresh else "Recorded results (files not rechecked)"
        lines = [
            display.title(label) + "  @" + job.id[:12],
            f"   {data['state'].upper()}    {data['completed']}/{data['total']} verified"
            f"    {size(data['verified_bytes'])} / {size(data['total_bytes'])}",
        ]
        if fresh:
            lines.append(f"   Job record unchanged    {data['recorded_state']}")
        else:
            lines.append(f"   Recheck offline with {display.program} local verify @{job.id[:12]}")
        if args.absolute_paths:
            lines.append("   Directory    " + _text(job.root.resolve(strict=True)))
        if data.get("problems_only"):
            lines.append(f"   Unverified    {len(data['files'])}    Failed    {data['failed']}")
        for row in data["files"]:
            if "reason" in row:
                detail = ", ".join(row.get("mismatch", []))
                lines.append(f"   {row['name']}    {row['reason']}    {detail}".rstrip())
            elif data.get("problems_only"):
                lines.append(f"   {row['name']}    {row['phase']}")
        reasons = {row.get("reason") for row in data["files"]}
        if "unsafe_local_job" in reasons or "unsafe_local_file" in reasons:
            lines.append(
                "   Check ownership and permissions. Use private regular files without extra links."
            )
        if "local_file_conflict" in reasons:
            lines.append("   Review conflicts and move aside incorrect files before retrying.")
        if fresh and data["failed"] and data["recorded_state"] in ("complete", "partial", "failed"):
            lines.append(
                f"   To fetch missing files with network access, use {display.program} local retry DIR"
            )
        if args.output:
            lines.append(f"   Saved {fmt.upper()}    {_text(args.output)}")
        display.frame(lines)
    return 2 if fresh and data["state"] != "complete" else 0
