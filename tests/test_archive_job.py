"""Foreground fallback using ordinary text, a mock HTTPS reader and a fake converter."""

from contextlib import redirect_stderr, redirect_stdout
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli, local_archive, sources
from fast_transfer.intake import InputProblem
from test_get_cli import PROJECT, record
from test_safe_download import Response


def hashes(name, data):
    return dict(
        name=name,
        size=len(data),
        md5=hashlib.md5(data).hexdigest(),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def archived(n, paired=False):
    row, _ = record(n, paired=paired)
    run = row["run_accession"]
    body = f"Ordinary placeholder for table {n}.\n".encode()
    row.update(
        fastq_ftp="",
        fastq_bytes="",
        fastq_md5="",
        sra_ftp=f"ftp.sra.ebi.ac.uk/vol1/sra/ERR000/{run}/{run}.sra",
        sra_md5=hashlib.md5(body).hexdigest(),
        sra_bytes=str(len(body)),
    )
    return row, {run + ".sra": body}


class ArchiveJob(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "destination"
        self.native, first = record(1)
        self.pair, second = archived(2, paired=True)
        self.single, third = archived(3)
        self.bodies = {**first, **second, **third}
        self.calls = []
        self.free = MagicMock(free=20 * 1024**3)
        for guard in (
            patch.dict(
                os.environ,
                HOME=str(self.root),
                XDG_STATE_HOME=str(self.root / "state"),
                PATH=str(self.root),
            ),
            patch("fast_transfer.space.shutil.disk_usage", return_value=self.free),
            patch("fast_transfer.download.open_public", side_effect=self.fetch),
            patch("fast_transfer.ena.file_report", side_effect=AssertionError("unexpected API")),
            patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")),
            patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        detector = patch.object(local_archive, "detect", return_value=self.root / "mock")
        self.detect = detector.start()
        self.addCleanup(detector.stop)
        conversion = patch.object(local_archive, "convert", side_effect=self.fake_convert)
        self.convert = conversion.start()
        self.addCleanup(conversion.stop)

    def fetch(self, url, deadline):
        self.assertTrue(url.startswith("https://"))
        name = url.rsplit("/", 1)[1]
        self.calls.append(name)
        return Response(self.bodies[name]), MagicMock(), 0

    def fake_convert(
        self, archive, output, *, run, layout, expected_sha256, timeout, max_output_bytes
    ):
        self.assertEqual(archive.name, run + ".sra")
        self.assertTrue(archive.is_absolute())
        self.assertFalse(self.output.exists())
        source = hashes(archive.name, archive.read_bytes())
        self.assertEqual(expected_sha256, source["sha256"])
        output.mkdir(mode=0o700)
        files = []
        for suffix in ("_1", "_2") if layout == "PAIRED" else ("",):
            name = run + suffix + ".fastq.gz"
            raw = b"Ordinary text, no sequence data.\n"
            data = gzip.compress(raw, mtime=0)
            (output / name).write_bytes(data)
            (output / name).chmod(0o600)
            files.append(
                dict(
                    **hashes(name, data),
                    origin="local_conversion",
                    gzip_verified=True,
                    uncompressed_bytes=len(raw),
                    uncompressed_sha256=hashlib.sha256(raw).hexdigest(),
                )
            )
        return dict(
            schema_version=1,
            status="verified",
            origin="local_conversion",
            run_accession=run,
            layout=layout,
            archive=source,
            files=files,
            total_bytes=sum(f["size"] for f in files),
        )

    def invoke(self, rows, *options, command="get", code=0, human=False):
        path = self.root / "input.json"
        path.write_text(json.dumps(rows))
        args = [command, PROJECT, "--ena-report", path, *options]
        if command == "get" and "--metadata-only" not in options:
            args.extend(["-o", self.output])
        if not human:
            args.append("--json")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(map(str, args)))
        text = out.getvalue()
        self.assertEqual((rc, err.getvalue()), (code, ""), text)
        if command == "get" and "--metadata-only" not in options:
            for sensitive in ("https://", "SYNTHETIC_PRIVATE_TITLE", str(self.root)):
                self.assertNotIn(sensitive, text)
        self.assertFalse(list(self.root.glob(".ft-archive-*")))
        return text if human else json.loads(text)

    def test_mixed_outputs_are_verified_and_attributed_separately(self):
        data = self.invoke(
            [self.native, self.pair, self.single],
            "--timeout",
            73,
            "--max-file-bytes",
            1024,
            "--label",
            "Batch 1",
        )
        self.assertEqual((data["state"], data["total"], data["completed"]), ("complete", 4, 4))
        self.assertEqual(data["label"], "Batch 1")
        self.assertEqual(self.calls, list(self.bodies))
        self.assertEqual(self.convert.call_count, 2)
        self.assertEqual(self.convert.call_args.kwargs["max_output_bytes"], 1024)
        self.assertEqual(self.convert.call_args.kwargs["timeout"], 73)
        report = self.output / "archive-report.json"
        self.assertEqual(json.loads(report.read_bytes()), data)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)
        self.assertCountEqual(
            [p.name for p in self.output.iterdir()],
            [report.name] + [f["name"] for f in data["files"]],
        )
        for f in data["files"]:
            path = self.output / f["name"]
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), f["sha256"])
            if f["origin"] == "ena":
                self.assertEqual(f["checksum_origin"], "ena_file_report")
                self.assertEqual(f["source_checksums"], {"md5": f["md5"]})
            else:
                self.assertTrue(f["gzip_verified"])
                self.assertEqual(f["checksum_origin"], "local_conversion")
                self.assertEqual(f["source_checksums"], {})
                self.assertEqual(f["source_archive"], f["run_accession"] + ".sra")
        for a in data["archives"]:
            self.assertEqual(a["source_checksums"], {"md5": a["md5"]})
            self.assertEqual(a["sha256"], hashlib.sha256(self.bodies[a["name"]]).hexdigest())
        self.assertFalse((self.root / "state").exists())

    def test_missing_tool_skips_archive_and_keeps_direct_files(self):
        self.detect.side_effect = InputProblem("sra_toolkit_required", "manual_review")
        empty = self.invoke([self.pair], code=2)
        self.assertEqual(empty["reason"], "sra_toolkit_required")
        self.assertEqual(empty["required_tool"], "fasterq-dump")
        self.assertEqual((empty["state"], empty["failed"], empty["report"]), ("failed", 2, None))
        self.assertFalse(self.output.exists())
        mixed = self.invoke([self.native, self.pair], code=2)
        self.assertEqual((mixed["state"], mixed["completed"], mixed["total"]), ("partial", 1, 3))
        self.assertEqual(self.calls, ["ERR000001.fastq.gz"])
        self.assertEqual(mixed["archives"][0]["phase"], "skipped")
        self.assertEqual(len(mixed["issues"]), 2)
        self.assertEqual(json.loads((self.output / mixed["report"]).read_bytes()), mixed)
        self.convert.assert_not_called()

    def test_frozen_runtime_cannot_relaunch_a_python_interpreter(self):
        with patch.object(sys, "frozen", True, create=True):
            data = self.invoke([self.single], code=2)
            self.assertEqual(data["reason"], "sra_isolation_runtime_required")
            self.assertIn("Python client", self.invoke([self.single], code=2, human=True))
        self.assertFalse(self.calls)
        self.detect.assert_not_called()
        self.convert.assert_not_called()

    def test_preview_metadata_and_direct_get_do_not_probe_toolkit(self):
        plan = self.invoke([self.single], command="plan", code=2)
        self.assertEqual(plan["issues"][0]["reason"], "sra_conversion_required")
        metadata = self.invoke([self.single], "--metadata-only")
        self.assertEqual(metadata["status"], "metadata")
        self.assertNotIn("archive_candidates", metadata["records"][0])
        direct = self.invoke([dict(self.native, sra_ftp="irrelevant")])
        self.assertEqual(direct["state"], "complete")
        self.assertTrue((self.output / ".ft").is_dir())
        self.assertEqual(self.calls, ["ERR000001.fastq.gz"])
        self.detect.assert_not_called()

    def test_no_fallback_for_other_issues_ambiguous_layout_or_unsafe_modes(self):
        cases = (
            ([self.pair, dict(self.native, status="controlled")], [], "plan_requires_review"),
            ([self.pair, dict(self.single, sra_md5="")], [], "plan_requires_review"),
            ([dict(self.pair, library_layout="")], [], "library_layout_unknown"),
            ([self.pair], ["-b"], "sra_foreground_required"),
            ([self.pair], ["--submit-only"], "sra_foreground_required"),
            ([self.pair], ["--timeout", 0], "invalid_download_budget"),
            ([self.pair], ["--label", "/invalid"], "invalid_job_label"),
            ([self.pair], ["--route", "mirror-1"], "mirror_unavailable"),
        )
        for rows, options, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.invoke(rows, *options, code=2)["reason"], reason)
        self.detect.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.calls)

    def test_volume_confirmation_and_space_include_the_archive_before_any_transfer(self):
        rows = [self.native, self.pair]
        total = int(self.native["fastq_bytes"]) + int(self.pair["sra_bytes"])
        config = self.root / "policy.json"
        config.write_text(json.dumps(dict(confirm_above_bytes=total - 1)))
        data = self.invoke(rows, "--config", config, code=2)
        self.assertEqual(data["reason"], "download_confirmation_required")
        self.assertEqual((data["planned_files"], data["planned_bytes"]), (2, total))
        self.assertEqual(data["reasons"], ["byte_threshold"])
        config.write_text(json.dumps(dict(confirm_above_percent=1)))
        data = self.invoke(rows, "--config", config, code=2)
        self.assertEqual(data["reasons"], ["free_space_threshold"])
        self.assertEqual(data["peak_bytes"], total + 2 * 1024**3)
        self.assertEqual(
            self.invoke(rows, "--yes", "--max-file-bytes", 1, code=2)["reason"],
            "file_budget_exceeded",
        )
        self.free.free = 6 * 1024**3
        self.assertEqual(self.invoke(rows, "--yes", code=2)["reason"], "disk_budget_exceeded")
        self.assertFalse(self.output.exists())
        self.assertFalse(self.calls)
        self.free.free = 20 * 1024**3
        self.assertEqual(self.invoke(rows, "--config", config, "--yes")["state"], "complete")

    def test_failed_source_checksum_skips_only_its_conversion(self):
        self.bodies["ERR000002.sra"] = self.bodies["ERR000002.sra"].replace(b"2", b"9")
        data = self.invoke([self.pair, self.single], code=2)
        self.assertEqual(data["reason"], "source_checksum_mismatch")
        self.assertEqual((data["state"], data["completed"], data["failed"]), ("partial", 1, 2))
        self.assertEqual(data["archives"][0]["phase"], "failed")
        self.assertEqual(self.convert.call_count, 1)
        self.assertEqual(self.convert.call_args.kwargs["run"], "ERR000003")
        self.assertEqual(
            {p.name for p in self.output.iterdir()}, {"ERR000003.fastq.gz", "archive-report.json"}
        )

    def test_failed_direct_source_does_not_mark_the_whole_batch_complete(self):
        self.bodies["ERR000001.fastq.gz"] = self.bodies["ERR000001.fastq.gz"].replace(b"1", b"9")
        data = self.invoke([self.native, self.pair], code=2)
        self.assertEqual((data["state"], data["completed"], data["failed"]), ("partial", 2, 1))
        self.assertEqual(data["issues"][0]["reason"], "source_checksum_mismatch")
        self.assertFalse((self.output / "ERR000001.fastq.gz").exists())

    def test_converter_failure_is_distinct_from_missing_tool_and_missing_confirmation(self):
        self.convert.side_effect = InputProblem("sra_conversion_failed", "manual_review")
        data = self.invoke([self.pair], code=2)
        self.assertEqual((data["state"], data["reason"]), ("failed", "sra_conversion_failed"))
        self.assertEqual(data["archives"][0]["phase"], "verified")
        self.assertEqual(data["archives"][0]["conversion_reason"], "sra_conversion_failed")
        self.assertNotIn("required_tool", data)
        self.assertFalse(self.output.exists())

    def test_incomplete_or_changed_pair_is_never_partially_published(self):
        for mode, reason in (("missing", "invalid_sra_result"), ("changed", "local_file_conflict")):

            def damaged(archive, folder, **kwargs):
                receipt = self.fake_convert(archive, folder, **kwargs)
                if mode == "missing":
                    receipt["files"].pop()
                else:
                    (folder / receipt["files"][-1]["name"]).write_bytes(b"changed")
                return receipt

            self.convert.side_effect = damaged
            with self.subTest(mode=mode):
                data = self.invoke([self.pair], code=2)
                self.assertEqual((data["reason"], data["failed"]), (reason, 2))
                self.assertFalse(self.output.exists())

    def test_preexisting_or_racing_directory_is_never_overwritten(self):
        self.output.mkdir(mode=0o700)
        self.assertEqual(self.invoke([self.pair], code=1)["reason"], "output_exists")
        self.assertFalse(self.calls)
        self.output.rmdir()

        def competing_writer(*args, **kwargs):
            receipt = self.fake_convert(*args, **kwargs)
            self.output.mkdir(mode=0o700)
            return receipt

        self.convert.side_effect = competing_writer
        self.assertEqual(self.invoke([self.pair], code=2)["reason"], "output_exists")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_earlier_file_changed_during_later_conversion_is_withheld(self):
        def change(archive, folder, **kwargs):
            result = self.fake_convert(archive, folder, **kwargs)
            staged = folder.parent / "verified" / "ERR000001.fastq.gz"
            staged.write_bytes(b"x" * staged.stat().st_size)
            return result

        self.convert.side_effect = change
        result = self.invoke([self.native, self.single], code=2)
        self.assertEqual(result["reason"], "local_file_conflict")
        self.assertEqual((result["state"], result["completed"]), ("partial", 1))
        self.assertNotIn("sha256", result["files"][0])
        self.assertFalse((self.output / "ERR000001.fastq.gz").exists())
        self.assertTrue((self.output / "ERR000003.fastq.gz").is_file())

    def test_undeclared_files_cannot_be_published(self):
        def unexpected(archive, folder, **kwargs):
            result = self.fake_convert(archive, folder, **kwargs)
            (folder.parent / "verified" / "undeclared.sra").write_bytes(b"not for delivery")
            return result

        self.convert.side_effect = unexpected
        self.assertEqual(self.invoke([self.single], code=2)["reason"], "unsafe_conversion_output")
        self.assertFalse(self.output.exists())

    def test_ineligible_candidates_fail_before_detection_or_download(self):
        resolve = sources.resolve
        for damage in ("duplicate", "controlled", "mismatched_run", "bad_url", "missing_md5"):

            def broken(args):
                plan = resolve(args)
                candidates = plan["records"][0]["archive_candidates"]
                entry = candidates[0]
                if damage == "duplicate":
                    candidates.append(entry)
                elif damage == "controlled":
                    entry["source"]["access"] = "controlled"
                elif damage == "mismatched_run":
                    entry["source"]["run_accession"] = "ERR999999"
                elif damage == "bad_url":
                    entry["url"] = "https://example.invalid/file"
                else:
                    entry.pop("md5")
                return plan

            with self.subTest(damage=damage), patch.object(sources, "resolve", side_effect=broken):
                self.assertEqual(
                    self.invoke([self.single], code=2)["reason"], "invalid_sra_candidate"
                )
        self.detect.assert_not_called()
        self.assertFalse(self.calls)
        self.assertFalse(self.output.exists())
