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

from fast_transfer import cli, client, local_control, local_delivery, local_jobs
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

    def invoke(self, *opts, code=0, list_only=False, human=False):
        args = (
            ["local", "deliveries", self.handle] if list_only else ["deliver", self.handle, *opts]
        )
        out = io.StringIO()
        with redirect_stdout(out):
            ret = cli.main([*map(str, args), *([] if human else ["--json"])])
        result = out.getvalue()
        self.assertEqual(ret, code, result)
        for hidden in (str(self.root), "PRIVATE", "https://", "A" * 48):
            self.assertNotIn(hidden, result)
        return result if human else json.loads(result)

    def test_ready_job_preview_explains_how_to_start_before_delivery(self):
        pending = self.root / "pending"
        local_jobs.submit_manifest(pending, self.job.spec["manifest"], 128, 30)
        job = local_jobs.Job(pending)
        local_control.register(job)
        self.handle = "@" + job.id[:10]
        preview = self.invoke(*self.copy)
        self.assertEqual((preview["status"], preview["next_local_action"]), ("planned", "run"))
        text = self.invoke(*self.copy, human=True)
        self.assertIn(f"local run {self.handle}", text)
        self.assertIn("Source not started", text)
        self.assertNotIn("--apply", text)
        self.assertEqual(self.invoke(list_only=True)["deliveries"], [])
        self.assertFalse(list(self.dest.iterdir()))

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
            reference = result["delivery_id"]
            path = self.job.meta / f"delivery-{reference}.json"
            before = path.read_bytes()
            remote = self.dest / DIRECTORY
            moved = self.dest / "moved"
            remote.rename(moved)
            self.assertEqual(self.invoke(*opts)["review"], result["review"])
            text = self.invoke(list_only=True, human=True)
            self.assertIn(reference, text)
            self.assertIn("file #1", text)
            self.assertIn("--after-review", text)
            blocked = self.invoke(*opts, *APPLY, code=2)
            self.assertEqual(blocked["reason"], "delivery_review_required")
            self.assertEqual(blocked["review"], result["review"])
            alias = ("--to", "ssh", "--host", HOST.upper(), "--directory", DIRECTORY)
            self.assertEqual(self.invoke(*alias, *APPLY, code=2)["review"], result["review"])
            short = self.invoke(*opts, *APPLY, "--after-review", reference[:8], code=2)
            self.assertEqual(short["reason"], "delivery_review_mismatch")
            retry = ("--after-review", reference)
            for args, reason in (
                ((*opts, *retry), "apply_required"),
                ((*opts, *retry, "--apply"), "delivery_confirmation_required"),
                ((*opts[:-1], "other", *retry, *APPLY), "delivery_review_mismatch"),
            ):
                self.assertEqual(self.invoke(*args, code=2)["reason"], reason)
            self.assertEqual(len(log.read_text().splitlines()), 1)
            self.assertFalse(remote.exists())
            self.assertEqual(path.read_bytes(), before)
            moved.rename(remote)
            done = self.invoke(*opts, *APPLY, *retry)
            self.assertEqual((done["verified"], done["existing"]), (2, 1))
            self.assertEqual(done["review_history"], [result["review"]])
            stale = self.invoke(*opts, *APPLY, *retry, code=2)
            self.assertEqual(stale["reason"], "delivery_review_mismatch")
            self.assertEqual(self.invoke(*opts, *APPLY)["existing"], 2)
            final = self.invoke(list_only=True)["deliveries"][0]
            self.assertEqual(final["review_history"], [result["review"]])
            self.assertEqual(len(log.read_text().splitlines()), 5)
        self.assertEqual(
            {p.name: p.read_bytes() for p in (self.dest / DIRECTORY).iterdir()}, self.files
        )

    def test_interrupted_file_and_checking_are_held_with_prior_review_history(self):
        with patch.object(local_delivery, "_apply_file", side_effect=KeyboardInterrupt):
            self.assertEqual(self.invoke(*self.copy, *APPLY, code=130)["status"], "interrupted")
        held = self.invoke(list_only=True)["deliveries"][0]
        self.assertEqual((held["status"], held["review"]["index"]), ("in_progress", 0))
        retry = (*self.copy, *APPLY, "--after-review", held["delivery_id"])
        path = self.job.meta / f"delivery-{held['delivery_id']}.json"
        before = path.read_bytes()
        alias = (*self.copy[:-1], str(self.dest) + "/")
        self.assertEqual(self.invoke(*alias, *APPLY, code=2)["reason"], "delivery_review_required")
        with local_jobs.directory(self.job.parts) as fd:
            self.assertTrue(local_jobs.acquire(fd))
            self.assertEqual(self.invoke(*retry, code=2)["reason"], "job_busy")
        self.assertEqual(path.read_bytes(), before)

        def interrupt_after_save(destination, data):
            local_jobs.save(destination, data)
            raise KeyboardInterrupt

        with patch.object(local_delivery, "save", side_effect=interrupt_after_save):
            self.invoke(*retry, code=130)
        checking = self.invoke(*self.copy, *APPLY, code=2)
        self.assertEqual(checking["review"]["status"], "checking")
        self.assertFalse(list(self.dest.iterdir()))
        done = self.invoke(*retry)
        self.assertEqual(done["review_history"], [held["review"], checking["review"]])
        self.assertEqual(done["verified"], 2)

    def test_receipt_changes_after_confirmation_require_a_new_review(self):
        plan = self.invoke(*self.copy)
        path = self.job.meta / f"delivery-{plan['delivery_id']}.json"
        pending = dict(plan, status="checking")

        def another_attempt(*args):
            local_jobs.save(path, pending)
            return True

        with patch.object(local_delivery, "_authorize", side_effect=another_attempt):
            self.assertEqual(self.invoke(*self.copy, *APPLY, code=2)["reason"],
                             "delivery_record_changed")
        self.assertEqual(local_jobs.read(path), pending)
        self.assertFalse(list(self.dest.iterdir()))
        local_jobs.save(path, dict(pending, job_id="0" * 64))
        self.assertEqual(self.invoke(*self.copy, *APPLY, code=2)["reason"],
                         "invalid_delivery_record")
        self.assertFalse(list(self.dest.iterdir()))

    def test_post_put_readback_errors_hold_new_and_legacy_s3_receipts(self):
        def existing(stream, entry, hashes, **kwargs):
            return dict(status="verified", sha256=hashes["sha256"], bytes=entry["size"], existing=True)

        for code in ("s3_readback_failed", "s3_readback_mismatch"):
            opts = ("--to", "s3", "--bucket", "test-bucket", "--prefix", code)
            with patch.object(local_delivery.local_s3, "upload", side_effect=InputProblem(code)) as put:
                held = self.invoke(*opts, *APPLY, code=2)
                reference = held["delivery_id"]
                self.assertEqual(held["status"], "review")
                self.assertEqual(held["review"]["reason"], code)
                self.invoke(*opts, *APPLY, code=2)
                path = self.job.meta / f"delivery-{reference}.json"
                old = local_jobs.read(path)
                old.update(status="partial", verified=1)
                old["files"][0]["status"] = "failed"
                old["files"].append(dict(index=1, status="verified", existing=False))
                local_jobs.save(path, old)
                blocked = self.invoke(*opts, *APPLY, code=2)
                self.assertEqual(blocked["reason"], "delivery_review_required")
                self.assertEqual(blocked["review"]["index"], 0)
                self.assertEqual(local_jobs.read(path), old)
                put.assert_called_once()
            with patch.object(local_delivery.local_s3, "upload", side_effect=existing):
                done = self.invoke(*opts, *APPLY, "--after-review", reference)
                self.assertEqual(done["review_history"], [blocked["review"]])
                self.assertEqual(done["review_history"][0]["status"], "partial")
                self.assertEqual(self.invoke(*opts, *APPLY)["existing"], 2)

    def test_unknown_link_output_is_held_across_output_name_ttl_and_endpoint_spelling(self):
        opts = ("--to", "link", "--bucket", "test-bucket", "--prefix", "private")
        target = (*opts, "--endpoint", "https://store.example.org", "--links-out", self.root / "a")
        other = (*opts, "--endpoint", "https://store.example.org:443/", "--ttl", "600",
                 "--links-out", self.root / "b")
        signed = dict(status="issued", url="https://store.example.org/PRIVATE",
                      expires_at="2099-01-01T00:00:00Z")
        with patch.object(local_delivery.local_links, "issue", return_value=signed) as issue:
            with patch.object(local_delivery, "write_new", side_effect=OSError):
                held = self.invoke(*target, *APPLY, code=2)
            reference = held["delivery_id"]
            path = self.job.meta / f"delivery-{reference}.json"
            first = local_jobs.read(path)
            self.assertEqual(first["reason"], "links_output_unknown")
            local_jobs.save(path, dict(first, ignored=signed["url"]))
            (self.root / "a").write_bytes(b"existing")
            old_file = self.invoke(*target, *APPLY, code=2)
            self.assertEqual(old_file["reason"], "delivery_review_required")
            collision = self.invoke(*target, *APPLY, "--after-review", reference, code=2)
            self.assertEqual(collision["reason"], "report_output_exists")
            self.assertEqual((self.root / "a").read_bytes(), b"existing")
            blocked = self.invoke(*other, *APPLY, code=2)
            self.assertEqual(blocked["reason"], "delivery_review_required")
            self.assertEqual(issue.call_count, 2)
            self.assertFalse((self.root / "b").exists())
            done = self.invoke(*other, *APPLY, "--after-review", reference)
            self.assertEqual(done["review_history"], [held["review"]])
            self.assertEqual(done["status"], "links_issued")
            self.assertNotIn("PRIVATE", path.read_text())
            self.assertEqual(issue.call_count, 4)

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
            rejected = self.invoke(*self.operator, *APPLY, "--after-review", done["delivery_id"], code=2)
            self.assertEqual(rejected["reason"], "operator_review_not_allowed")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[-1], self.job.spec["manifest"])

    def test_lost_ack_blocks_blind_replay(self):
        with patch.object(
            client, "request", side_effect=InputProblem("api_unreachable", "manual_review")
        ) as send:
            first = self.invoke(*self.operator, *APPLY, code=2)
            self.assertEqual(first["status"], "submission_unknown")
            reference = first["delivery_id"]
            path = self.job.meta / f"delivery-{reference}.json"
            before = path.read_bytes()
            with patch.object(client, "read_token") as credentials:
                alt = ("--to", "baidu", "--api", "https://OPERATOR.example.org:443/",
                       "--token-file", self.token)
                for opts in (self.operator, alt):
                    result = self.invoke(*opts, *APPLY, code=2)
                    self.assertEqual(result["reason"], "operator_submission_unknown")
                    blocked = self.invoke(*opts, *APPLY, "--after-review", reference, code=2)
                    self.assertEqual(blocked["reason"], "operator_review_not_allowed")
                credentials.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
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
