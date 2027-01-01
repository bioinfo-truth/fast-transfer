"""Offline CLI delivery acceptance with synthetic local files and operator responses."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli, client, local_control, local_jobs
from fast_transfer.intake import InputProblem
from test_local_ssh import FAKE, HOST, DIRECTORY

APPLY = ("--apply", "--yes")


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.batch = self.root / "source"
        self.dest = self.root / "out"
        self.dest.mkdir(mode=0o700)
        for context in [
            patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state")),
            patch(
                "fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=100 * 1024**3)
            ),
            patch("fast_transfer.local_copy._space"),
        ]:
            context.start()
            self.addCleanup(context.stop)
        link = "https://example.org/release"
        source = dict(
            version="v1",
            access="public",
            record_url=link,
            checksum_url=link,
            redistribution=dict(status="reviewed", note="PRIVATE", basis_url=link),
        )
        self.files = {"readme.txt": b"first", "values.tsv": b"other"}
        entries = [
            dict(
                name=name,
                source=source,
                size=len(body),
                url=link + "/" + name,
                sha256=hashlib.sha256(body).hexdigest(),
            )
            for name, body in self.files.items()
        ]
        manifest = dict(schema_version=1, files=entries)
        local_jobs.submit_manifest(self.batch, manifest, 128, 30)
        for name, body in self.files.items():
            path = self.batch / name
            path.write_bytes(body)
            path.chmod(0o600)
        self.job = local_jobs.Job(self.batch)
        local_control.register(self.job)
        self.handle = "@" + self.job.id[:10]
        self.job.execute("run")
        self.copy = ("--to", "local", "--directory", self.dest)
        self.token = self.root / "token"
        self.token.write_text("A" * 48)
        self.token.chmod(0o600)
        self.operator = (
            "--to",
            "cloud",
            "--api",
            "https://operator.example.org",
            "--token-file",
            self.token,
        )

    def invoke(self, *opts, code=0, list_only=False):
        args = (
            ["local", "deliveries", self.handle] if list_only else ["deliver", self.handle, *opts]
        )
        out = io.StringIO()
        with redirect_stdout(out):
            ret = cli.main([*map(str, args), "--json"])
        result = out.getvalue()
        self.assertEqual(ret, code, result)
        for hidden in (str(self.root), "PRIVATE", "https://", "A" * 48):
            self.assertNotIn(hidden, result)
        return json.loads(result)

    def test_preview_no_receipt_or_writes_then_copy_and_verify_existing(self):
        self.assertEqual(self.invoke(*self.copy)["status"], "planned")
        self.assertEqual(
            self.invoke(*self.copy, "--apply", code=2)["reason"], "delivery_confirmation_required"
        )
        self.assertEqual(self.invoke(*self.copy, "--yes", code=2)["reason"], "apply_required")
        self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(self.invoke(list_only=True)["deliveries"], [])
        done = self.invoke(*self.copy, *APPLY)
        self.assertEqual(
            (done["verified"], done["existing"], done["recipient_confirmed"]), (2, 0, False)
        )
        self.assertEqual(self.invoke(*self.copy, *APPLY)["existing"], 2)
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, self.files)
        receipts = self.invoke(list_only=True)["deliveries"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["status"], "verified")
        self.assertEqual(self.job.control("status")["state"], "complete")

    def test_all_sources_rechecked_before_first_write(self):
        (self.batch / "values.tsv").write_bytes(b"xxxxx")
        self.assertEqual(
            self.invoke(*self.copy, *APPLY, code=2)["reason"], "delivery_source_changed"
        )
        self.assertFalse(list(self.dest.iterdir()))
        with patch.object(client, "request") as send:
            self.invoke(*self.operator, *APPLY, code=2)
            send.assert_not_called()
        with local_jobs.directory(self.job.parts) as fd:
            self.assertTrue(local_jobs.acquire(fd))
            self.assertEqual(self.invoke(*self.copy, *APPLY, code=2)["reason"], "job_busy")

    def test_copy_conflict_does_not_overwrite_and_can_be_recovered(self):
        existing = self.dest / "readme.txt"
        existing.write_bytes(b"other")
        existing.chmod(0o600)
        result = self.invoke(*self.copy, *APPLY, code=2)
        self.assertEqual(
            (result["status"], result["failed"], result["verified"]), ("partial", 1, 1)
        )
        self.assertEqual(existing.read_bytes(), b"other")
        existing.rename(self.root / "moved")
        self.assertEqual(self.invoke(*self.copy, *APPLY)["existing"], 1)
        self.assertEqual(existing.read_bytes(), self.files[existing.name])

    def test_nas_requires_real_mount_and_checks_identity_for_the_whole_batch(self):
        args = ("--to", "nas", "--directory", self.dest)
        self.assertEqual(self.invoke(*args, *APPLY, code=2)["reason"], "nas_mount_required")
        args = (*args, "--mount", self.dest)
        self.assertEqual(self.invoke(*args, *APPLY, code=2)["reason"], "nas_mount_missing")
        self.assertFalse(list(self.dest.iterdir()))

        def mount_id(fd):
            return 2 if os.fstat(fd).st_ino == self.dest.stat().st_ino else 1

        with patch("fast_transfer.local_copy._mount_id", side_effect=mount_id):
            self.assertEqual(self.invoke(*args, *APPLY)["verified"], 2)

    def test_rejects_same_directory_and_crossed_arguments(self):
        for args in [
            ("--to", "local", "--directory", self.batch),
            (*self.copy, "--host", HOST),
            (*self.copy, "--ttl", "60"),
            ("--to", "ssh", "--host", "-V", "--directory", "x"),
        ]:
            self.invoke(*args, *APPLY, code=2)
        self.assertFalse(list(self.dest.iterdir()))

    def test_mock_ssh_ambiguous_write_halts_and_rechecks_on_explicit_retry(self):
        fake = self.root / "ssh"
        fake.write_text(f"#!{sys.executable}\n" + FAKE)
        fake.chmod(0o700)
        log = self.root / "log"
        opts = ("--to", "ssh", "--host", HOST, "--directory", DIRECTORY)
        with patch.dict(
            os.environ, PATH=str(self.root), DEST=str(self.dest), MODE="drop-ack", LOG=str(log)
        ):
            self.assertEqual(self.invoke(*opts)["status"], "planned")
            self.assertFalse(log.exists())
            result = self.invoke(*opts, *APPLY, code=2)
            self.assertEqual(result["status"], "review")
            self.assertEqual(result["files"][0]["reason"], "ssh_publish_unknown")
            self.assertEqual(len(log.read_text().splitlines()), 1)
            os.environ["MODE"] = "ok"
            done = self.invoke(*opts, *APPLY)
            self.assertEqual((done["verified"], done["existing"]), (2, 1))
        self.assertEqual(
            {p.name: p.read_bytes() for p in (self.dest / DIRECTORY).iterdir()}, self.files
        )

    def test_baidu_default_only_in_cloud_mode_and_queue_is_not_delivery(self):
        with patch.object(client, "request") as send:
            plan = self.invoke(*self.operator)
            self.assertEqual(plan["destination"], "baidu")
            send.assert_not_called()
            send.return_value = dict(status="queued", request_id=plan["order_id"])
            done = self.invoke(*self.operator, *APPLY)
            self.assertEqual(
                (done["status"], done["verified"], done["delivered"]), ("queued", 0, False)
            )
            self.assertEqual(self.invoke(*self.operator, *APPLY)["status"], "already_queued")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[-1], self.job.spec["manifest"])

    def test_lost_ack_blocks_blind_replay(self):
        with patch.object(
            client, "request", side_effect=InputProblem("api_unreachable", "manual_review")
        ) as send:
            first = self.invoke(*self.operator, *APPLY, code=2)
            self.assertEqual(first["status"], "submission_unknown")
            result = self.invoke(*self.operator, *APPLY, code=2)
            self.assertEqual(result["reason"], "operator_submission_unknown")
            self.assertEqual(send.call_count, 1)

    def test_local_v2_source_does_not_authorize_operator_fetch(self):
        alternate = self.root / "local-only"
        url = "https://example.org/data"
        entry = dict(
            name="data",
            url=url,
            size=1,
            sha256="1" * 64,
            source=dict(
                access="public",
                kind="https",
                version="1",
                record_url=url,
                checksum_origin="provided",
            ),
        )
        local_jobs.submit_manifest(
            alternate, dict(scope="local", schema_version=2, files=[entry]), 10, 30
        )
        self.handle = alternate
        with patch.object(client, "request") as send:
            self.assertEqual(
                self.invoke(*self.operator, *APPLY, code=2)["reason"],
                "redistribution_review_required",
            )
            send.assert_not_called()
