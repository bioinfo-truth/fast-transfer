"""Foreground-only ENA archive fallback. Never register temporary source jobs."""

import json
import os
from pathlib import Path
import sys
import tempfile

from . import ena, local_archive, local_jobs, local_report, local_routes
from .intake import InputProblem
from .local_jobs import directory, require


REASON = "sra_conversion_required"
REPORT = "archive-report.json"


def _candidates(plan):
    """Only consume the resolver's unambiguous, public, archive-only records."""
    native = plan["manifest"]["files"]
    require(len(native) + len(plan["issues"]) <= local_jobs.LOCAL_FILES, "too_many_local_files")
    require(
        all(
            entry["source"].get("kind") == "ena" and entry["source"].get("file_type") == "fastq"
            for entry in native
        ),
        "invalid_sra_candidate",
    )
    archives = []
    names = {entry["name"] for entry in native}
    seen = {entry["source"]["run_accession"] for entry in native}
    for issue in plan["issues"]:
        index = issue.get("index")
        require(type(index) is int and 0 <= index < len(plan["records"]), "invalid_sra_candidate")
        record = plan["records"][index]
        run = record.get("run_accession")
        options = record.get("archive_candidates")
        require(
            record.get("index") == index
            and record.get("reason") == REASON
            and record.get("access") == issue.get("access") == "public"
            and record.get("files") == []
            and isinstance(run, str)
            and ena.RUN.fullmatch(run)
            and issue.get("run_accession") == run
            and run not in seen
            and isinstance(options, list)
            and len(options) == 1,
            "invalid_sra_candidate",
        )
        seen.add(run)
        entry = options[0]
        require(
            isinstance(entry, dict) and isinstance(entry.get("source"), dict),
            "invalid_sra_candidate",
        )
        source = entry["source"]
        require(
            source.get("kind") == "ena"
            and source.get("file_type") == "sra"
            and all(
                source.get(k) == record.get(k)
                for k in ("run_accession", "study_accession", "sample_accession")
            )
            and source.get("version") == (record.get("last_updated") or record.get("first_public")),
            "invalid_sra_candidate",
        )
        layout = (record.get("library_layout") or "").upper()
        require(layout in ("SINGLE", "PAIRED"), "library_layout_unknown")
        suffixes = ("_1", "_2") if layout == "PAIRED" else ("",)
        outputs = [run + suffix + ".fastq.gz" for suffix in suffixes]
        names.update(outputs)
        archives.append((entry, layout, outputs))
    require(len(names) <= local_jobs.LOCAL_FILES, "too_many_local_files")
    combined = dict(plan["manifest"], files=native + [entry for entry, _, _ in archives])
    require(local_jobs.assess_local(combined)["status"] == "accepted", "invalid_sra_candidate")
    return archives, combined


def _stage(folder, published, files):
    # The private staging area is never delivered until the full batch is rechecked.
    with directory(folder) as src, directory(published) as dst:
        for row in files:
            name = row["name"]
            try:
                os.link(name, name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
            except FileNotFoundError:
                continue  # _recheck records missing files and withholds both mates.
            os.unlink(name, dir_fd=src)


def _recheck(published, files, archives):
    """Re-read after all conversions. Earlier outputs may have changed in the meantime."""
    pending = [f for f in files if f["phase"] == "verified"]
    with directory(published) as fd:
        checks = local_report._check_all(fd, pending, [{} for _ in pending])
    failed = {
        row.get("source_archive", row["name"]): check["reason"]
        for row, check in zip(pending, checks)
        if check["phase"] != "verified"
    }
    for row in pending:
        reason = failed.get(row.get("source_archive", row["name"]))
        if reason:
            (published / row["name"]).unlink(missing_ok=True)
            row.update(phase="failed", reason=reason)
            for key in (
                "sha256",
                "md5",
                "gzip_verified",
                "uncompressed_bytes",
                "uncompressed_sha256",
            ):
                row.pop(key, None)
    for archive in archives:
        if archive["name"] in failed:
            archive["conversion_reason"] = failed[archive["name"]]
    expected = {f["name"] for f in files if f["phase"] == "verified"}
    require({p.name for p in published.iterdir()} == expected, "unsafe_conversion_output")


def _convert(downloads, published, archive, layout, names, limit, timeout):
    run = archive["run_accession"]
    folder = downloads.parent / run
    result = local_archive.convert(
        downloads / archive["name"],
        folder,
        run=run,
        layout=layout,
        expected_sha256=archive["sha256"],
        timeout=timeout,
        max_output_bytes=limit,
    )
    files = result.get("files", [])
    require(
        result.get("status") == "verified"
        and result.get("origin") == "local_conversion"
        and result.get("run_accession") == run
        and result.get("layout") == layout
        and all(
            result.get("archive", {}).get(k) == archive[k]
            for k in ("name", "size", "md5", "sha256")
        )
        and all(
            f.keys()
            >= {"name", "size", "md5", "sha256", "uncompressed_bytes", "uncompressed_sha256"}
            for f in files
        )
        and [f["name"] for f in files] == names
        and all(
            f.get("gzip_verified") is True and f.get("origin") == "local_conversion" for f in files
        )
        and 0 < sum(f["size"] for f in files) == result.get("total_bytes") <= limit
        and 0 < sum(f["uncompressed_bytes"] for f in files) <= limit,
        "invalid_sra_result",
    )
    _stage(folder, published, files)
    return files


def _process(downloads, published, native, candidates, receipts, skipped, limit, timeout):
    files, archives = [], []

    def source(entry):
        receipt = receipts.get(entry["name"])
        row = dict(
            name=entry["name"],
            size=entry["size"],
            origin="ena",
            **local_report.source_metadata(entry),
        )
        if receipt is None:
            return dict(row, phase="skipped", reason=skipped or "download_incomplete")
        if receipt["phase"] != "verified":
            return dict(row, phase="failed", reason=receipt.get("reason", "download_incomplete"))
        if any(receipt.get(k) != v for k, v in row["source_checksums"].items()):
            return dict(row, phase="failed", reason="source_checksum_mismatch")
        return dict(row, phase="verified", md5=receipt["md5"], sha256=receipt["sha256"])

    for entry in native:
        row = source(entry)
        if row["phase"] == "verified":
            _stage(downloads, published, [row])
        files.append(row)
    for entry, layout, names in candidates:
        archive = source(entry)
        archive.update(layout=layout, outputs=names)
        archives.append(archive)
        origin = {k: archive[k] for k in ("run_accession", "study_accession", "sample_accession")}
        origin.update(
            file_type="fastq",
            origin="local_conversion",
            source_archive=archive["name"],
            checksum_origin="local_conversion",
            source_checksums={},
        )
        reason = archive.get("reason")
        if reason is None:
            try:
                derived = _convert(downloads, published, archive, layout, names, limit, timeout)
            except InputProblem as exc:
                reason = exc.code
        if reason:
            archive["conversion_reason"] = reason
            files.extend(dict(origin, name=name, phase="failed", reason=reason) for name in names)
        else:
            keys = (
                "name",
                "size",
                "md5",
                "sha256",
                "gzip_verified",
                "uncompressed_bytes",
                "uncompressed_sha256",
            )
            files.extend(dict(origin, phase="verified", **{k: f[k] for k in keys}) for f in derived)
    _recheck(published, files, archives)
    return files, archives


def _summary(plan, files, archives):
    passed = [f for f in files if f["phase"] == "verified"]
    missing = [
        dict(name=f["name"], reason=f["reason"], run_accession=f["run_accession"])
        for f in files
        if f["phase"] != "verified"
    ]
    result = dict(
        schema_version=1,
        mode="archive_get",
        generated_at=ena.now(),
        provenance={
            k: plan[k] for k in ("kind", "accession", "origin", "retrieved_at", "plan_sha256")
        },
        state="complete" if not missing else "partial" if passed else "failed",
        total=len(files),
        completed=len(passed),
        failed=len(missing),
        verified_bytes=sum(f["size"] for f in passed),
        files=files,
        archives=archives,
        issues=missing,
        report=REPORT if passed else None,
    )
    if missing:
        reasons = {f["reason"] for f in missing}
        result["reason"] = missing[0]["reason"] if len(reasons) == 1 else "multiple_failures"
        if "sra_toolkit_required" in reasons:
            result["required_tool"] = "fasterq-dump"
    return result


def _show(result, display, size):
    if display.json:
        print(json.dumps(result), flush=True)
    else:
        print(display.title("ENA / " + result["state"].upper()))
        print(
            f"   {result['completed']}/{result['total']} files verified, "
            f"{size(result['verified_bytes'])}. Converted file hashes are local."
        )
        if "required_tool" in result:
            print("   SRA Toolkit required for archive-only records (fasterq-dump on PATH).")
        if any(i["reason"] == "sra_isolation_runtime_required" for i in result["issues"]):
            print("   Use the Python client for offline conversion with the installed toolkit.")
        for item in result["issues"][:8]:
            print(f"   ! {item['name']}  {item['reason']}")
        if result["report"]:
            print("   Output directory contains " + REPORT + ". No resumable job was registered.")
        else:
            print("   No output published. Use --json for the full list.")
    return 0 if result["state"] == "complete" else 2


def command(args, plan, display, size):
    """Return None to preserve normal plan review and direct-file workflows."""
    if (
        plan.get("kind") != "ena"
        or not plan.get("issues")
        or plan.get("metadata_only")
        or args.command != "get"
        or any(issue.get("reason") != REASON for issue in plan["issues"])
    ):
        return None
    from . import sources

    require(not args.background and not args.submit_only, "sra_foreground_required")
    label = getattr(args, "label", None)
    if label is not None:
        local_jobs.validate_label(label)
    candidates, manifest = _candidates(plan)
    output = args.output.absolute()
    require(".ft" not in output.parts and ".." not in output.parts, "unsafe_conversion_path")
    if os.path.lexists(output):
        raise InputProblem("output_exists")
    config = sources.policy(args.config)
    limit = args.max_file_bytes if args.max_file_bytes is not None else config["max_file_bytes"]
    timeout = args.timeout if args.timeout is not None else config["timeout"]
    require(0 < limit < 2**62 and 0 < timeout < 2**31, "invalid_download_budget")
    transfer = local_routes.configuration(args, manifest["files"])
    native = plan["manifest"]["files"]
    skipped = None
    try:
        require(
            not getattr(sys, "frozen", False) and sys.executable, "sra_isolation_runtime_required"
        )
        local_archive.detect()
    except InputProblem as exc:
        skipped = exc.code
        manifest = plan["manifest"]
        names = {f["name"] for f in native}
        transfer["mirrors"] = {k: v for k, v in transfer["mirrors"].items() if k in names}
    entries = manifest["files"]
    require(all(f["size"] <= limit for f in entries), "file_budget_exceeded")
    total = sum(f["size"] for f in entries)
    peak = total if skipped else total + (len(candidates) + 1) * limit
    sources._allow(
        args, dict(total=len(entries), total_bytes=total, peak_bytes=peak), display, size, config
    )
    if not skipped:
        local_archive._space(output.parent, total + 2 * limit)
    if not display.json and entries:
        print(
            f"   Downloading {len(entries)} files ({size(total)}) to temporary storage.", flush=True
        )
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".ft-archive-") as work:
        downloads, published = Path(work) / "sources", Path(work) / "verified"
        published.mkdir(mode=0o700)
        receipts = {}
        if entries:
            local_jobs.submit_manifest(downloads, manifest, limit, timeout, transfer=transfer)
            received = local_jobs.Job(downloads).execute("run")
            receipts = {row["name"]: row for row in received["files"]}
            if not display.json:
                print("   Preparing local outputs and checking file contents.", flush=True)
        files, archives = _process(
            downloads, published, native, candidates, receipts, skipped, limit, timeout
        )
        result = _summary(plan, files, archives)
        if label is not None:
            result["label"] = label
        if result["completed"]:
            sources.write_new(published / REPORT, json.dumps(result) + "\n")
            local_archive._publish(published, output)
            fd = os.open(output.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return _show(result, display, size)
