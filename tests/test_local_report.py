"""Synthetic text, owner-only local files and no transport calls."""

import argparse
from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli, local_control, local_jobs, local_report
from fast_transfer.intake import InputProblem


def content(i):
    return f"Public notes {i:04}\n".encode()


def entry(i, version="2026.12"):
    return dict(
        name=f"table-{i:04}.txt",
        url=f"https://example.org/private-input-{i}",
        size=len(content(i)),
        sha256=hashlib.sha256(content(i)).hexdigest(),
        source=dict(
            version=version,
            access="public",
            record_url="https://example.org/record",
            checksum_url="https://example.org/checksums",
            redistribution=dict(
                status="reviewed", basis_url="https://example.org/policy", note="PRIVATE NOTE"
            ),
        ),
    )


class LocalReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "batch"
        for mock in (
            patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "registry")),
            patch("fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=20 * 1024**3)),
            patch("fast_transfer.local_jobs.download_verified", side_effect=AssertionError("offline")),
            patch("socket.getaddrinfo", side_effect=AssertionError("offline")),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def submit(self, files):
        path = self.root / "input.json"
        path.write_text(json.dumps(dict(schema_version=1, files=files)))
        local_jobs.submit(self.output, path, 10 * 1024**2, 30)
        job = local_jobs.Job(self.output)
        local_control.register(job)
        self.handle = "@" + job.id[:8]
        return job

    def put(self, i, body=None):
        path = self.output / entry(i)["name"]
        path.write_bytes(content(i) if body is None else body)
        path.chmod(0o600)
        return path

    def invoke(self, *options, code=0):
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--json", action="store_true")
        parser = argparse.ArgumentParser()
        local_report.add_parser(parser.add_subparsers(dest="action"), common)
        args = parser.parse_args(list(map(str, options)))
        out = io.StringIO()
        with redirect_stdout(out):
            result = local_report.command(args, cli.Display(args), cli.size)
        self.assertEqual(result, code, out.getvalue())
        for hidden in ("https://", "example.org", "PRIVATE NOTE", "private-input-"):
            self.assertNotIn(hidden, out.getvalue())
        return out.getvalue()

    def tree(self):
        return {
            p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
            for p in self.output.rglob("*") if p.is_file()
        }

    def test_verify_finds_stale_record_without_repair_or_ledger_writes(self):
        job = self.submit([entry(i) for i in range(3)])
        paths = [self.put(i) for i in range(3)]
        self.assertEqual(job.execute("run")["state"], "complete")
        paths[0].unlink()
        paths[1].write_bytes(content(9))
        before = self.tree()
        cached = json.loads(self.invoke("report", self.handle, "--json"))
        self.assertEqual((cached["mode"], cached["state"]), ("report", "complete"))
        row = json.loads(self.invoke("verify", self.output, "--json", code=2))
        self.assertEqual((row["mode"], row["recorded_state"], row["state"]),
                         ("verify", "complete", "partial"))
        self.assertEqual((row["completed"], row["failed"], row["verified_bytes"]),
                         (1, 2, len(content(2))))
        missing, conflict, good = row["files"]
        self.assertEqual(missing["reason"], "local_file_missing")
        self.assertEqual(conflict["reason"], "local_file_conflict")
        self.assertIn("source_sha256", conflict["mismatch"])
        self.assertNotIn("md5", conflict)
        self.assertEqual(good["source_checksums"], dict(sha256=entry(2)["sha256"]))
        self.assertEqual(good["md5"], hashlib.md5(content(2)).hexdigest())
        self.assertEqual(good["source_version"], "2026.12")
        self.assertEqual(good["path"], good["name"])
        self.assertNotIn(str(self.root), json.dumps(row))
        self.assertEqual(self.tree(), before)
        self.assertEqual(job.control("status")["state"], "complete")
        self.assertIn("files not rechecked", self.invoke("report", self.output))
        self.assertIn("local_file_missing", self.invoke("verify", self.handle, code=2))

    def test_pending_and_repaired_files_keep_their_recorded_phase(self):
        job = self.submit([entry(0), entry(1)])
        self.assertEqual(local_report.report(job)["files"][0]["phase"], "pending")
        self.assertEqual(local_report.verify(job)["state"], "failed")
        self.put(0, b"wrong length")
        self.put(1)
        self.assertEqual(job.execute("run")["state"], "partial")
        self.assertEqual(local_report.verify(job)["files"][0]["mismatch"], ["size"])
        self.put(0)
        result = local_report.verify(job)
        self.assertEqual((result["state"], result["recorded_state"]), ("complete", "partial"))
        self.assertEqual(result["files"][0]["recorded_reason"], "local_file_conflict")
        self.assertNotIn("reason", result["files"][0])
        self.assertEqual(job.control("status")["state"], "partial")

    def test_checks_all_source_digests_and_preexisting_secondary_receipt(self):
        first = entry(0)
        first["md5"] = hashlib.md5(content(0)).hexdigest().upper()
        first.pop("sha256")
        job = self.submit([first, dict(entry(1), md5="0" * 32)])
        self.put(0)
        self.put(1)
        verified, conflict = local_report.verify(job)["files"]
        self.assertEqual(verified["source_checksums"], dict(md5=first["md5"].lower()))
        self.assertEqual(verified["sha256"], entry(0)["sha256"])
        self.assertEqual(conflict["mismatch"], ["source_md5"])
        with job.locked() as record:
            receipt = dict(sha256="0" * 64, md5=first["md5"].lower())
            local_jobs.save(job.path, dict(record, receipts=[receipt, None]))
        result = local_report.verify(job)["files"][0]
        self.assertEqual(result["mismatch"], ["recorded_sha256"])

    def test_worker_exclusion_and_interruption_do_not_touch_parts(self):
        job = self.submit([entry(0)])
        partial = job.parts / entry(0)["name"]
        partial.write_bytes(content(0))
        with local_jobs.directory(job.parts) as worker:
            self.assertTrue(local_jobs.acquire(worker))
            with self.assertRaisesRegex(InputProblem, "job_busy"):
                local_report.verify(job)
            self.assertEqual(local_report.report(job)["state"], "ready")
        with job.locked() as record:
            local_jobs.save(job.path, dict(record, active=0, state="running"))
        before = self.tree()
        result = local_report.verify(job)
        self.assertEqual(result["recorded_state"], "interrupted")
        self.assertEqual(result["files"][0]["reason"], "local_file_missing")
        self.assertEqual(self.tree(), before)

    def test_replacement_while_hashing_a_later_file_is_detected(self):
        job = self.submit([entry(0), entry(1)])
        first = self.put(0)
        self.put(1)
        original = local_report._check_file

        def check(root, current, previous):
            with local_jobs.directory(job.parts) as worker:
                self.assertFalse(local_jobs.acquire(worker))
            if current["name"] == entry(1)["name"]:
                first.rename(self.root / "saved")
                self.put(0, content(2))
            return original(root, current, previous)

        with patch.object(local_report, "_check_file", side_effect=check):
            result = local_report.verify(job)
        self.assertEqual(result["files"][0]["reason"], "local_file_changed")
        self.assertEqual(result["completed"], 1)

    def test_links_fifos_and_public_permissions_are_skipped(self):
        job = self.submit([entry(i) for i in range(6)])
        outside = self.root / "unrelated"
        outside.write_bytes(content(0))
        (job.root / entry(0)["name"]).symlink_to(outside)
        os.link(self.put(1), self.root / "alias")
        os.mkfifo(job.root / entry(2)["name"])
        self.put(3).chmod(0o640)
        (job.root / entry(4)["name"]).mkdir()
        self.put(5)
        result = local_report.verify(job)
        self.assertEqual(result["completed"], 1)
        self.assertEqual([r.get("reason") for r in result["files"]],
                         ["unsafe_local_file"] * 3 + ["unsafe_local_job", "unsafe_local_file", None])
        self.assertEqual(outside.read_bytes(), content(0))

    def test_tsv_and_json_export_escape_untrusted_metadata_and_select_paths(self):
        self.output = self.root / "path\twith\ncontrols"
        versions = ["=1+2", "  +2", "-3", "@value", "https://example.org/hidden", "一\u202e二"]
        self.submit([entry(i, v) for i, v in enumerate(versions)])
        for i in range(len(versions)):
            self.put(i)
        dest = self.root / "handoff.tsv"
        result = json.loads(self.invoke("verify", self.handle, "--json", "-o", dest))
        self.assertEqual(result["state"], "complete")
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dest.stat().st_nlink, 1)
        tsv = dest.read_text()
        self.assertNotIn(str(self.root), tsv)
        self.assertNotIn("example.org", tsv)
        self.assertNotIn("\u202e", tsv)
        rows = list(csv.DictReader(io.StringIO(tsv), delimiter="\t"))
        self.assertEqual([r["source_version"] for r in rows[:4]], ["'" + v for v in versions[:4]])
        self.assertEqual(rows[4]["source_version"], "[redacted]")
        self.assertEqual((rows[0]["source_md5"], rows[0]["source_sha256"]), ("", entry(0)["sha256"]))
        tsv = self.invoke("report", self.output, "--format", "tsv", "--absolute-paths")
        self.assertEqual(len(tsv.splitlines()), len(versions) + 1)
        self.assertIn(r"path\twith\ncontrols", tsv)
        dest = self.root / "handoff.json"
        result = self.invoke("report", self.handle, "--json", "--absolute-paths", "-o", dest)
        self.assertEqual(dest.read_text(), result)
        self.assertEqual(json.loads(result)["files"][0]["path"], str(self.output / entry(0)["name"]))

    def test_only_known_provenance_fields_can_reach_a_report(self):
        origin = dict(
            kind="catalog", accession="tables@v1", retrieved_at="2026-12-01T12:00:00Z",
            url="https://example.invalid/private", note="PRIVATE NOTE",
        )
        local_jobs.submit_manifest(self.output, dict(schema_version=1, files=[entry(0)]),
                                   1024, 30, provenance=origin)
        job = local_jobs.Job(self.output)
        result = local_report.report(job)
        self.assertEqual(result["manifest_sha256"], local_jobs.digest(job.spec["manifest"]))
        self.assertEqual(result["provenance"], dict(
            kind="catalog", accession="tables@v1", retrieved_at="2026-12-01T12:00:00Z",
        ))
        tsv = local_report._tsv(result)
        self.assertIn("tables@v1", tsv)
        self.assertNotIn("example.invalid", tsv)
        link = entry(1)
        link["source"] = dict(kind="https", checksum_origin="provided", access="public",
                              record_url=link["url"], version="edited")
        origin = dict(kind="https", accession="https://example.invalid/private")
        local_jobs.submit_manifest(self.root / "link", dict(schema_version=2, scope="local", files=[link]),
                                   1024, 30, provenance=origin)
        linked = local_report.report(local_jobs.Job(self.root / "link"))
        self.assertEqual(linked["provenance"], {"kind": "https"})
        self.assertEqual(linked["files"][0]["checksum_origin"], "provided")
        self.assertNotIn("https://", json.dumps(linked))
        metadata = entry(0)
        metadata["source"].update(
            run_accession="RUN_001", study_accession="GROUP_009", sample_accession="SAMPLE_012",
            file_type="text", private_note="PRIVATE NOTE",
        )
        projected = local_report.source_metadata(metadata)
        self.assertEqual(projected["run_accession"], "RUN_001")
        self.assertEqual(projected["file_type"], "text")
        self.assertNotIn("PRIVATE NOTE", json.dumps(projected))

    def test_export_never_overwrites_existing_files_or_internal_job_paths(self):
        job = self.submit([entry(0)])
        existing = self.root / "existing"
        existing.write_text("preserve")
        alias = self.root / "dest"
        alias.symlink_to(existing)
        hidden = self.root / "meta"
        hidden.symlink_to(job.meta)
        before = self.tree()
        for dest in (existing, alias):
            with self.assertRaisesRegex(InputProblem, "report_output_exists"):
                self.invoke("report", self.handle, "-o", dest)
        for dest in (job.meta / "data", hidden / "data", job.root / entry(0)["name"]):
            with self.assertRaisesRegex(InputProblem, "report_output_conflict"):
                self.invoke("report", self.handle, "-o", dest)
        with self.assertRaisesRegex(InputProblem, "report_format_conflict"):
            self.invoke("report", self.handle, "--json", "--format", "tsv")
        self.assertEqual(existing.read_text(), "preserve")
        self.assertEqual(self.tree(), before)

    def test_failed_only_preserves_indexes_and_totals(self):
        job = self.submit([entry(i) for i in range(1000)])
        failed = [1, 270, 500, 670, 999]
        for i in range(1000):
            if i not in failed:
                self.put(i)
        dest = self.root / "failed.tsv"
        row = json.loads(self.invoke("verify", self.handle, "--json", "--failed-only",
                                     "-o", dest, code=2))
        self.assertEqual((row["completed"], row["total"], row["failed"]), (995, 1000, 5))
        self.assertEqual([f["index"] for f in row["files"]], failed)
        self.assertEqual(len(dest.read_text().splitlines()), 6)
        for i in failed:
            self.put(i)
        self.assertEqual(local_report.verify(job)["completed"], 1000)
        self.assertEqual(job.control("status")["state"], "ready")

    def test_problems_only_reports_pending_active_and_failed_without_reading_files(self):
        job = self.submit([entry(0), entry(1, "=1+1"), entry(2), entry(3)])
        for i in range(4):
            self.put(i, content(9) if i == 1 else None)
        active = []

        def pause_after_check(entry, count, index, checking):
            if index == 2:
                active.append(json.loads(self.invoke("report", self.handle, "--problems-only", "--json")))
                job.control("pause")

        with patch.object(local_report, "_check_all", side_effect=AssertionError("report rechecked")):
            self.assertEqual(job.execute("run", pause_after_check)["state"], "paused")
            self.assertEqual(len(active), 1)
            self.assertEqual([r["phase"] for r in active[0]["files"]], ["failed", "checking", "pending"])
            dest = self.root / "pending.tsv"
            report = json.loads(self.invoke("report", self.handle, "--problems-only", "--json",
                                            "-o", dest))
            text = self.invoke("report", self.output, "--problems-only")
            failures = json.loads(self.invoke("report", self.handle, "--failed-only", "--json"))
        self.assertEqual((report["mode"], report["state"]), ("report", "paused"))
        self.assertTrue(report["problems_only"])
        self.assertNotIn("failed_only", report)
        self.assertEqual((report["completed"], report["failed"], report["total"]), (2, 1, 4))
        self.assertEqual([r["index"] for r in report["files"]], [1, 3])
        self.assertEqual([r["index"] for r in failures["files"]], [1])
        self.assertNotIn("problems_only", failures)
        self.assertNotIn(entry(0)["name"], text)
        self.assertNotIn(entry(2)["name"], text)
        self.assertIn("local_file_conflict", text)
        self.assertIn("table-0003.txt    pending", text)
        self.assertIn("2/4 verified", text)
        self.assertIn("files not rechecked", text)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        table = list(csv.DictReader(io.StringIO(dest.read_text()), delimiter="\t"))
        self.assertEqual([r["phase"] for r in table], ["failed", "pending"])
        self.assertEqual(table[0]["source_version"], "'=1+1")
        for row in table:
            for key in ("total", "completed", "failed", "total_bytes", "verified_bytes", "state"):
                self.assertEqual(row[key], str(report[key]))

    def test_problems_only_rechecks_stale_completion_and_exports_an_empty_worklist(self):
        job = self.submit([entry(0), entry(1, "https://example.org/private"), entry(2)])
        paths = [self.put(i) for i in range(3)]
        job.execute("run")
        paths[1].unlink()
        self.put(2, content(8))
        before = self.tree()
        cached = json.loads(self.invoke("report", self.handle, "--problems-only", "--json"))
        self.assertEqual((cached["mode"], cached["state"], cached["files"]), ("report", "complete", []))
        dest = self.root / "current.json"
        fresh = json.loads(self.invoke("verify", self.handle, "--problems-only", "--json",
                                       "-o", dest, code=2))
        self.assertEqual(json.loads(dest.read_bytes()), fresh)
        self.assertEqual((fresh["mode"], fresh["state"], fresh["recorded_state"]),
                         ("verify", "partial", "complete"))
        self.assertEqual([r["index"] for r in fresh["files"]], [1, 2])
        self.assertEqual([r["reason"] for r in fresh["files"]],
                         ["local_file_missing", "local_file_conflict"])
        self.assertEqual(fresh["files"][0]["source_version"], "[redacted]")
        self.assertNotIn(str(self.root), dest.read_text())
        self.assertEqual(self.tree(), before)
        text = self.invoke("verify", self.output, "--problems-only", code=2)
        self.assertIn("local_file_missing", text)
        self.assertNotIn(entry(0)["name"], text)
        self.put(1)
        self.put(2)
        for action in ("report", "verify"):
            data = json.loads(self.invoke(action, self.handle, "--problems-only", "--json"))
            self.assertEqual((data["completed"], data["total"], data["files"]), (3, 3, []))
            table = self.invoke(action, self.handle, "--problems-only", "--format", "tsv")
            self.assertEqual(len(table.splitlines()), 1)
            self.assertIn("completed", table.splitlines()[0].split("\t"))
            self.assertIn("Unverified    0", self.invoke(action, self.handle, "--problems-only"))

    def test_problems_only_retains_demo_and_https_head_provenance_without_links(self):
        demo = dict(kind="demo", accession="https://example.org/private", note="PRIVATE NOTE")
        local_jobs.submit_manifest(self.output, dict(schema_version=1, files=[entry(0)]),
                                   1024, 30, provenance=demo)
        result = json.loads(self.invoke("report", self.output, "--problems-only", "--json"))
        self.assertEqual(result["provenance"], {"kind": "demo"})
        head = entry(1)
        head["source"] = dict(kind="https", checksum_origin="https_head", access="public",
                              record_url=head["url"], version="report-v2")
        job = self.root / "head"
        local_jobs.submit_manifest(job, dict(schema_version=2, scope="local", files=[head]),
                                   1024, 30, provenance=dict(kind="https", accession=head["url"]))
        data = json.loads(self.invoke("verify", job, "--problems-only", "--json", code=2))
        self.assertEqual(data["provenance"], {"kind": "https"})
        self.assertEqual(data["files"][0]["checksum_origin"], "https_head")
        table = self.invoke("report", job, "--problems-only", "--format", "tsv")
        self.assertIn("https_head", table)

    def test_report_filters_are_mutually_exclusive(self):
        self.submit([entry(0)])
        dest = self.root / "ambiguous.json"
        for action in ("verify", "report"):
            stream = io.StringIO()
            with redirect_stdout(stream):
                code = cli.main(["local", action, self.handle, "--json", "--failed-only",
                                 "--problems-only", "-o", str(dest)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(stream.getvalue())["reason"], "invalid_arguments")
            self.assertFalse(dest.exists())
