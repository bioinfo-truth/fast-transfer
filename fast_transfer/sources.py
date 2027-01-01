"""Plan and submit reviewed, local-only source snapshots."""

import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from urllib.parse import unquote

from . import ena, local_catalog, local_control, local_routes
from .intake import InputProblem, load_manifest, public_url, safe_name
from .local_jobs import Job, LOCAL_BYTES, assess_local, digest, local_manifest, submit_manifest
from .local_report import _cell
from .space import DiskProbe

DEFAULTS = dict(
    confirm_above_bytes=50_000_000_000,
    confirm_above_percent=30,
    max_file_bytes=1024**3,
    timeout=1800,
)


def policy(path=None):
    override = load_manifest(path, max_bytes=8192) if path else {}
    if (
        not isinstance(override, dict)
        or set(override) - set(DEFAULTS)
        or any(type(value) is not int or not 0 <= value < 2**63 for value in override.values())
    ):
        raise InputProblem("invalid_transfer_policy")
    config = {**DEFAULTS, **override}
    if (
        config["confirm_above_percent"] > 100
        or not 0 < config["timeout"] <= 2**31 - 1
        or not config["max_file_bytes"]
    ):
        raise InputProblem("invalid_transfer_policy")
    return config


def _https(args):
    url = args.input
    parsed = public_url(url)
    name = safe_name(args.name or unquote(parsed.path.rsplit("/", 1)[-1]))
    details = {
        k: getattr(args, k) for k in ("md5", "sha256", "size") if getattr(args, k) is not None
    }
    checksum_origin = "provided"
    if args.probe:
        from .source_probe import complete

        checksum_origin = complete(url, details)
    version = args.source_version or details.get("sha256") or args.md5 or "unspecified"
    entry = dict(
        name=name,
        url=url,
        **details,
        source=dict(
            kind="https",
            access="public",
            record_url=url,
            version=version,
            checksum_origin=checksum_origin,
        ),
    )
    return dict(
        kind="https",
        retrieved_at=ena.now(),
        origin="head" if args.probe else "provided",
        records=[],
        issues=[],
        manifest=dict(schema_version=2, scope="local", files=[entry]),
    )


def _catalog(reference):
    if "@" not in reference:
        choices = local_catalog.show(reference)["items"]
        if len(choices) != 1 or choices[0]["status"] != "available":
            problem = InputProblem("catalog_version_required", "manual_review")
            problem.intake_report = dict(
                choices=[
                    choice["reference"] for choice in choices if choice["status"] == "available"
                ]
            )
            raise problem
        reference = choices[0]["reference"]
    manifest = local_catalog.lookup(reference)
    return dict(
        kind="catalog",
        accession=reference,
        origin="file",
        records=[],
        issues=[],
        retrieved_at=ena.now(),
        manifest=manifest,
    )


def _raw(args):
    value = args.input
    if value.startswith("https://"):
        if args.ena_report or args.metadata_only:
            raise InputProblem("invalid_source_options")
        return _https(args)
    if args.probe or any(
        getattr(args, key) is not None
        for key in ("name", "size", "md5", "sha256", "source_version")
    ):
        raise InputProblem("invalid_source_options")
    if "://" in value:
        public_url(value)
        raise InputProblem("invalid_url")
    if value.isascii() and ena.ACCESSION.fullmatch(value.upper()):
        return ena.resolve(value, report=args.ena_report, metadata_only=args.metadata_only)
    if args.ena_report or args.metadata_only:
        raise InputProblem("invalid_accession")
    if value.startswith("catalog:"):
        return _catalog(value[8:])
    if value.startswith("manifest:") or "/" in value or value.endswith(".json"):
        manifest = local_manifest(Path(value.removeprefix("manifest:")))
        if isinstance(manifest, dict) and "plan_version" in manifest:
            return _saved(manifest)
        return dict(
            kind="manifest",
            origin="file",
            retrieved_at=ena.now(),
            manifest=manifest,
            records=[],
            issues=[],
        )
    if re.match(r"(?i)([SED]R[RPXS]|PRJ(?:NA|EB|DB)|SAM[NED])\d", value):
        raise InputProblem("invalid_accession")
    return _catalog(value)


def _matches_records(plan):
    """Reconstruct the file columns, then reuse the parser for the saved source mapping."""
    rows, offset = [], 0
    files = plan["manifest"]["files"]
    if len(plan["records"]) > len(files):
        return False
    for i, record in enumerate(plan["records"]):
        if (
            not isinstance(record, dict)
            or type(record.get("index")) is not int
            or record["index"] != i
        ):
            return False
        names = record.get("files")
        if not isinstance(names, list) or not names or offset + len(names) > len(files):
            return False
        batch = files[offset : offset + len(names)]
        if names != [item["name"] for item in batch]:
            return False
        row = {key: record.get(key) for key in ena.FIELDS[:13]}
        for field, key in (("ftp", "url"), ("bytes", "size"), ("md5", "md5")):
            row["fastq_" + field] = ";".join(str(item.get(key, "")) for item in batch)
        rows.append(row)
        offset += len(batch)
    if offset != len(files):
        return False
    checked = ena.parse(rows, plan["accession"], origin=plan["origin"])
    return not checked["issues"] and all(
        checked[k] == plan[k] for k in ("records", "accession", "manifest")
    )


def _consistent(plan):
    kind = plan.get("kind")
    keys = {
        "kind",
        "origin",
        "records",
        "issues",
        "retrieved_at",
        "manifest",
        "plan_version",
        "schema_version",
        "metadata_only",
        "total",
        "record_count",
        "total_bytes",
        "status",
    }
    if kind in ("catalog", "ena"):
        keys.add("accession")
    if (
        set(plan) != keys
        or kind not in ("https", "manifest", "catalog", "ena")
        or any(
            type(plan[k]) is not int
            for k in ("schema_version", "plan_version", "total", "total_bytes", "record_count")
        )
        or plan["schema_version"] != 1
        or plan["plan_version"] != 1
        or plan["status"] != "ready"
        or plan["metadata_only"] is not False
        or plan["issues"] != []
        or not isinstance(plan["records"], list)
        or not isinstance(plan["retrieved_at"], str)
        or not isinstance(plan["manifest"], dict)
        or not isinstance(plan.get("accession", ""), str)
    ):
        return False
    timestamp = datetime.strptime(plan["retrieved_at"], "%Y-%m-%dT%H:%M:%SZ")
    if timestamp.strftime("%Y-%m-%dT%H:%M:%SZ") != plan["retrieved_at"]:
        return False
    manifest = plan["manifest"]
    if assess_local(manifest)["status"] != "accepted":
        return False
    files = manifest["files"]
    if (
        plan["total"] != len(files)
        or plan["total_bytes"] != sum(item["size"] for item in files)
        or plan["record_count"] != len(plan["records"])
    ):
        return False
    if kind == "ena":
        return plan["origin"] in ("file", "api") and _matches_records(plan)
    if plan["records"]:
        return False
    if kind == "https":
        source = files[0]["source"]
        return (
            manifest["schema_version"] == 2
            and len(files) == 1
            and source["kind"] == "https"
            and plan["origin"] in ("provided", "head")
            and (source["checksum_origin"] != "https_head" or plan["origin"] == "head")
        )
    if kind == "catalog":
        local_catalog._reference(plan["accession"])
        if manifest["schema_version"] != 1:
            return False
    return plan["origin"] == "file"


def _saved(plan):
    # Fingerprints detect edits but do not authenticate snapshots. A newly
    # fingerprinted malformed file must not bypass the same intake checks.
    plan = plan.copy()
    fingerprint = plan.pop("plan_sha256", None)
    try:
        valid = fingerprint == digest(plan) and _consistent(plan)
    except (ValueError, RecursionError, OverflowError):
        valid = False
    if not valid:
        raise InputProblem("plan_not_executable", "manual_review")
    return {
        k: plan[k]
        for k in ("kind", "origin", "records", "issues", "retrieved_at", "manifest", "accession")
        if k in plan
    }


def resolve(args):
    raw = _raw(args)
    records, items = raw["records"], raw["issues"]
    if not args.metadata_only:
        manifest = raw["manifest"]
        report = assess_local(manifest)
        if report["status"] != "accepted":
            if report["status"] == "rejected" and (not items or manifest.get("files")):
                # Never print the rejected manifest or user-supplied network location.
                problem = InputProblem("intake_rejected")
                problem.intake_report = report
                raise problem
            for entry in report["files"]:
                items.extend(
                    dict(index=entry["index"], reason=row["code"]) for row in entry["reasons"]
                )
        files = manifest["files"]
    else:
        files = []
    plan = dict(
        plan_version=1,
        schema_version=1,
        **raw,
        metadata_only=args.metadata_only,
        total=len(files),
        record_count=len(records),
        total_bytes=sum(e["size"] for e in files if type(e.get("size")) is int),
        status="review" if items else "metadata" if args.metadata_only else "ready",
    )
    plan["plan_sha256"] = digest(plan)
    return plan


def _table(plan):
    data = io.StringIO()
    writer = csv.writer(data, delimiter="\t", lineterminator="\n")
    keys = (*ena.FIELDS[:13], "access", "reason")
    writer.writerow((*keys, "name", "bytes", "md5", "sha256", "url"))
    lookup = {f["name"]: f for f in plan["manifest"]["files"]}
    rows = plan["records"] or [dict(files=list(lookup), access="public")]
    for row in rows:
        values = [_cell(row.get(key) or "") for key in keys]
        for name in row.get("files") or [""]:
            f = lookup.get(name, {})
            writer.writerow(
                values + [_cell(f.get(k, "")) for k in ("name", "size", "md5", "sha256", "url")]
            )
    return data.getvalue()


def write_new(path, content):
    """Owner-only publication, including when another writer wins the name."""
    if ".ft" in path.parent.resolve(strict=True).parts:
        raise InputProblem("report_output_conflict")
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(content.encode("utf-8"))
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, path)
        owned = os.fstat(tmp.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return owned


def _review(plan, args, display, size):
    if args.format == "tsv" and display.json and not args.output:
        raise InputProblem("report_format_conflict")
    if args.output:
        if args.format == "tsv":
            write_new(args.output, _table(plan))
        else:
            payload = json.dumps(plan, ensure_ascii=False, separators=(",", ":")) + "\n"
            if len(payload.encode()) > LOCAL_BYTES:
                raise InputProblem("plan_too_large", "manual_review")
            write_new(args.output, payload)
    if display.json:
        print(json.dumps(plan), flush=True)
    elif args.format == "tsv" and not args.output:
        print(_table(plan), end="")
    else:
        print(display.title(f"{plan['kind'].upper()}  /  {plan['status'].upper()}"))
        prefix = f"{plan['record_count']} records    " if plan["kind"] == "ena" else ""
        print(f"   {prefix}{plan['total']} files    {size(plan['total_bytes'])}")
        print("   No data files downloaded.")
        if args.output:
            print("   Saved " + args.format.upper() + "  " + _cell(args.output))
        for entry in plan["manifest"]["files"][:8]:
            print(
                "   "
                + entry["name"]
                + "   "
                + (size(entry["size"]) if "size" in entry else "size unknown")
            )
        for issue in plan["issues"][:8]:
            print("   ! " + (issue.get("run_accession") or "") + "  " + issue["reason"])
        if len(plan["issues"]) > 8 or plan["total"] > 8:
            print("   Use --json or -o FILE for the full list.")
        if plan["status"] == "ready":
            ref = "INPUT"
            if args.output and args.format == "json" and str(args.output).isprintable():
                value = str(args.output)
                ref = shlex.quote(
                    value if "/" in value and not value.startswith("-") else "./" + value
                )
            print(f"   Next  {display.program} get {ref} -o DIR")
        elif plan["kind"] == "https" and plan["issues"]:
            print("   Provide --size BYTES and --sha256 HASH or --md5 HASH from a trusted source.")
            if not args.probe:
                print("   Or use --probe for a public, credential-free HTTPS HEAD request.")
    return 2 if plan["issues"] else 0


def _allow(args, plan, display, size, config):
    volume = DiskProbe().directory(args.output.parent, writable=True)
    total = plan["total_bytes"]
    reasons = []
    if total > config["confirm_above_bytes"]:
        reasons.append("byte_threshold")
    if plan.get("peak_bytes", total) * 100 > volume.free * config["confirm_above_percent"]:
        reasons.append("free_space_threshold")
    if not reasons or args.yes:
        return
    if not display.json and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            estimate = size(total)
            if plan.get("peak_bytes", total) > total:
                estimate += f" downloaded, up to {size(plan['peak_bytes'])} workspace"
            reply = input(f"Download {plan['total']} files ({estimate}) to this computer? [y/N] ")
        except EOFError:
            reply = ""
        if reply.lower() in ("yes", "y"):
            return
    problem = InputProblem("download_confirmation_required", "manual_review")
    problem.intake_report = dict(reasons=reasons, planned_bytes=total, planned_files=plan["total"])
    if "peak_bytes" in plan:
        problem.intake_report["peak_bytes"] = plan["peak_bytes"]
    raise problem


def add_parser(sub, common):
    for command, help_text in [
        ("plan", "preview a source without downloading data"),
        ("get", "start a verified local download or export metadata"),
    ]:
        cmd = sub.add_parser(
            command,
            parents=[common],
            help=help_text,
            description=help_text
            + ". Keep plans private. They may contain source URLs and manifest notes.",
        )
        cmd.add_argument(
            "input",
            metavar="INPUT",
            help="Run/project ID, name@version, public HTTPS URL or manifest/plan.json",
        )
        cmd.add_argument(
            "-o",
            "--output",
            type=Path,
            metavar="PATH",
            help="new directory for data or a new file for plan/metadata",
        )
        cmd.add_argument("--metadata-only", action="store_true", help="export ENA records only")
        cmd.add_argument(
            "--format",
            choices=("json", "tsv"),
            help="private plan or metadata format (default JSON, .tsv selects TSV)",
        )
        cmd.add_argument(
            "--ena-report", type=Path, metavar="FILE", help="use a saved ENA JSON response offline"
        )
        cmd.add_argument(
            "--size", type=int, metavar="BYTES", help="known length of a public HTTPS object"
        )
        cmd.add_argument(
            "--probe",
            action="store_true",
            help="ask a public HTTPS link for size and full SHA-256 with HEAD",
        )
        cmd.add_argument("--md5", help="expected source MD5 for a public link")
        cmd.add_argument("--sha256", help="expected source SHA-256 for a public link")
        cmd.add_argument("--name", help="filename override for a public link")
        cmd.add_argument("--source-version", help="version label for a public link")
        if command == "get":
            cmd.add_argument(
                "--background", "-b", action="store_true", help="run a detached worker"
            )
            cmd.add_argument(
                "--submit-only", action="store_true", help="save a ready job without starting it"
            )
            cmd.add_argument("--max-file-bytes", type=int)
            cmd.add_argument("--timeout", type=int, help="seconds per file")
            cmd.add_argument(
                "--label", metavar="NAME", help="short display name for this local job"
            )
            local_routes.add_options(cmd)
            cmd.add_argument("--config", type=Path, help="local JSON transfer policy")
            cmd.add_argument(
                "--yes",
                "-y",
                action="store_true",
                help="confirm volume thresholds for this download",
            )


def command(args, display, size):
    if args.format is None:
        export = args.command == "plan" or args.metadata_only
        args.format = (
            "tsv" if export and args.output and args.output.suffix.lower() == ".tsv" else "json"
        )
    if args.command == "get":
        if args.metadata_only:
            if args.background or args.submit_only or args.yes:
                raise InputProblem("invalid_source_options")
        elif not args.output or args.format != "json" or (args.background and args.submit_only):
            raise InputProblem(
                "output_directory_required" if not args.output else "invalid_source_options"
            )
    plan = resolve(args)
    if args.command == "plan" or args.metadata_only:
        return _review(plan, args, display, size)
    if plan["issues"]:
        from . import archive_job

        fallback = archive_job.command(args, plan, display, size)
        if fallback is not None:
            return fallback
        problem = InputProblem("plan_requires_review", "manual_review")
        problem.intake_report = dict(issues=plan["issues"], planned_files=plan["total"])
        raise problem
    transfer = local_routes.configuration(args, plan["manifest"]["files"])
    config = policy(args.config)
    _allow(args, plan, display, size, config)
    origin = {
        k: plan[k]
        for k in ("kind", "accession", "retrieved_at", "plan_sha256", "origin")
        if k in plan
    }
    row = submit_manifest(
        args.output,
        plan["manifest"],
        args.max_file_bytes if args.max_file_bytes is not None else config["max_file_bytes"],
        args.timeout if args.timeout is not None else config["timeout"],
        transfer=transfer,
        label=args.label,
        provenance=origin,
        metadata=plan["records"] if plan["kind"] == "ena" else None,
    )
    job = Job(args.output)
    try:
        local_control.register(job)
    except (OSError, ValueError):
        row["warning"] = "registration_failed"
    if args.submit_only:
        local_control.show_job(row, display, size)
        return 0
    if args.background:
        result = local_control.background(job, "run")
        if row.get("warning"):
            result["warning"] = row["warning"]
        if display.json:
            print(json.dumps(result), flush=True)
        else:
            print(display.title("Background worker started") + "  @" + job.id[:12])
            handle = "DIR" if row.get("warning") else "@" + job.id[:12]
            print(f"   Watch  {display.program} local status {handle} --watch")
        return 0
    return local_control.foreground(job, "run", display, size, warning=row.get("warning"))
