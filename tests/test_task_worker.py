"""Two orders sharing a private Task workspace must not spend one disk allowance twice."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import test_task_upload as fixture
from fast_transfer.intake import InputProblem
from fast_transfer.space import MARGIN, RESERVE, SOURCE_OVERHEAD
from fast_transfer.task import Task, main as task_command
from fast_transfer.task_cleanup import cleanup_file, main as clean_command
from fast_transfer.task_inspect import inspect_commit
from fast_transfer.task_retry import recover_part_receipt, retry_unknown_part
from fast_transfer.upload_stage import safe_reason


class Workers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = {"fixture.fna": b"x" * 4096}
        self.manifest = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/ncbi-ecoli/manifest.json").read_bytes()
        )
        fixture.TaskUploadTests.configure(self)
        self.other = Task.create(self.root, self.manifest)
        self.download = fixture.TaskUploadTests.download.__get__(self)
        self.busy = "task_worker_busy"

    def test_one_files_allowance_cannot_admit_both_sources(self):
        first, other = self.task, self.other
        before = other.view()
        usage = shutil.disk_usage(self.root)
        left = RESERVE + MARGIN + SOURCE_OVERHEAD + os.statvfs(self.root).f_frsize
        second = Mock(side_effect=self.download)

        def overlap(*args, **kwargs):
            with self.assertRaisesRegex(InputProblem, self.busy):
                other.next_source(downloader=second)
            self.assertEqual(other.view(), before)
            second.assert_not_called()
            return self.download(*args, **kwargs)

        with patch("shutil.disk_usage", return_value=usage._replace(free=left)):
            first.next_source(downloader=overlap)
        self.assertEqual(other.next_source(downloader=second)["status"], "source_verified")
        second.assert_called_once()

    def test_worker_released_after_source_error_without_phase_change_in_peer(self):
        before = self.other.view()

        def stop(*args, **kwargs):
            with self.assertRaisesRegex(InputProblem, self.busy):
                self.other.next_source(downloader=self.download)
            raise OSError("synthetic source failure")

        with self.assertRaises(OSError):
            self.task.next_source(downloader=stop)
        self.assertEqual(self.other.view(), before)
        self.other.next_source(downloader=self.download)

    def test_busy_worker_cannot_consume_credentials_receipts_or_retry(self):
        self.other.next_source(downloader=self.download)
        other = self.other
        before = other.view()
        spec = before["task_spec_sha256"]
        factory = Mock()
        proof = self.root / "proof.json"
        proof.write_text(
            json.dumps(
                dict(
                    job_id=other.job_id, task_spec_sha256=spec, path="/fixture", fs_id=1, bytes=4096
                )
            )
        )
        proof.chmod(0o600)
        operations = (
            lambda: fixture.run_next(other, factory, fixture.ACCOUNT),
            lambda: fixture.run_next(other, factory, fixture.ACCOUNT, readback_only=True),
            lambda: retry_unknown_part(
                other, factory, fixture.ACCOUNT, 0, approved_task_spec_sha256=spec
            ),
            lambda: recover_part_receipt(
                other, 0, fixture.ACCOUNT, 0, approved_task_spec_sha256=spec
            ),
            lambda: inspect_commit(
                other, factory, fixture.ACCOUNT, proof, approved_task_spec_sha256=spec
            ),
            lambda: cleanup_file(other, 0),
            lambda: other.recover_source(0),
            lambda: other.reset_incomplete_source(0),
        )

        def overlap(*args, **kwargs):
            for i, operation in enumerate(operations):
                with self.subTest(operation=i), self.assertRaisesRegex(InputProblem, self.busy):
                    operation()
            self.assertEqual(other.view(), before)
            return self.download(*args, **kwargs)

        self.task.next_source(downloader=overlap)
        factory.assert_not_called()
        self.assertEqual(safe_reason(self.busy), self.busy)

    def test_independent_workspaces_do_not_block_each_other(self):
        other_root = self.root / "separate"
        other_root.mkdir(mode=0o700)
        independent = Task.create(other_root, self.manifest)

        def overlap(*args, **kwargs):
            independent.next_source(downloader=self.download)
            return self.download(*args, **kwargs)

        self.task.next_source(downloader=overlap)
        self.assertEqual(independent.view()["files"][0]["phase"], "source_verified")

    def test_cli_reports_busy_without_opening_authorization(self):
        self.other.next_source(downloader=self.download)
        args = ["--tasks-dir", str(self.root)]
        job = self.other.job_id
        before = self.other.view()
        upload_args = [
            job,
            "--approve-job",
            job,
            "--approved-task-sha256",
            before["task_spec_sha256"],
            "--authorization",
            str(self.root / "missing"),
            "--expected-account-sha256",
            fixture.ACCOUNT,
            "--sdk-helper",
            "unused",
            "--sdk-helper-sha256",
            "a" * 64,
            "--sdk-guard",
            "unused",
            "--sdk-guard-sha256",
            "a" * 64,
        ]
        with (
            self.task.worker(),
            patch("fast_transfer.task_upload.SDKRequestEncoder"),
            patch("fast_transfer.task_upload.private_file") as auth,
            patch("fast_transfer.task_upload.TaskHTTP") as http,
        ):
            for cmd, options in (
                (task_command, ["download-next", job]),
                (fixture.main, upload_args),
                (clean_command, [job, "--index", "0"]),
            ):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cmd(args + options), 2)
                result = json.loads(output.getvalue())
                self.assertEqual((result["status"], result["reason"]), ("busy", self.busy))
                self.assertNotIn(self.task.job_id, output.getvalue())
            auth.assert_not_called()
            http.assert_not_called()
        self.assertEqual(self.other.view(), before)
