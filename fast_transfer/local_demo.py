"""An offline first run using real storage, checksums and the job ledger."""

import hashlib
import json
import os
import sys
from pathlib import Path
import tempfile

from . import local_control, local_report
from .intake import InputProblem
from .local_jobs import Job, submit_manifest


def _run(directory, keep):
    payloads = {"hello.txt": b"hello\n", "demo.txt": b"demo\n"}
    entries = []
    for name, data in payloads.items():
        url = "https://offline.invalid/" + name
        entries.append(
            dict(
                name=name,
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                url=url,
                source=dict(
                    kind="https",
                    record_url=url,
                    checksum_origin="provided",
                    version="synthetic-v1",
                    access="public",
                ),
            )
        )
    manifest = dict(schema_version=2, scope="local", files=entries)
    submit_manifest(
        directory, manifest, 1024, 30, label="Offline demo", provenance={"kind": "demo"}
    )
    for name, data in payloads.items():
        fd = os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(fd)
    job = Job(directory)
    job.execute("run")
    result = local_report.verify(job)
    result.update(demo=True, kept=keep, registered=False, downloaded_bytes=0)
    if keep:
        try:
            local_control.register(job)
            result["registered"] = True
        except (OSError, ValueError):
            result["warning"] = "registration_failed"
    return result


def command(args, display, size):
    if args.output is None:
        with tempfile.TemporaryDirectory(prefix="ft-practice-") as tmp:
            result = _run(Path(tmp) / "batch", False)
    else:
        if ".ft" in args.output.parent.resolve(strict=True).parts:
            raise InputProblem("report_output_conflict")
        result = _run(args.output, True)
    ok = result["state"] == result["recorded_state"] == "complete"
    if display.json:
        print(json.dumps(result), flush=True)
    else:
        print(display.title("OFFLINE DEMO  /  " + ("VERIFIED" if ok else "CHECK FILES")))
        for entry in result["files"]:
            passed = entry["phase"] == "verified"
            print(
                "   " + display.paint("OK" if passed else "!!", "1;32" if passed else "1;31"),
                entry["name"],
                " ",
                size(entry["size"]),
                " ",
                entry.get("reason", ""),
            )
        print(
            f"   {result['completed']}/{result['total']} verified  /  {size(result['verified_bytes'])}  /  no network"
        )
        if not result["kept"]:
            print("   Temporary files removed. To keep a practice job, run")
            print(f"   {display.program} demo --local -o practice")
        elif result["registered"]:
            print(f"   {display.program} verify @{result['job_id'][:12]}")
            link = "web" if sys.stdout.isatty() else "web --session-file NEW_FILE"
            print(f"   {display.program} board --once   or   {display.program} {link}")
        else:
            print("   Index unavailable. Use local register DIR with your output directory.")
    return 0 if ok else 2
