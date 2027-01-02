"""Resume the exact committed object with no new upload admissions or mutations."""

import json
import unittest
from unittest.mock import patch

import test_task_upload as fixture
from fast_transfer.task import Task
from fast_transfer.upload_stage import StageFailure


class ReadbackTests(unittest.TestCase):
    setUpClass = classmethod(lambda cls: fixture.TaskUploadTests.setUpClass())
    configure = fixture.TaskUploadTests.configure
    download = fixture.TaskUploadTests.download
    prepare = fixture.TaskUploadTests.prepare
    factory = fixture.TaskUploadTests.factory
    run_upload = fixture.TaskUploadTests.run_upload
    count = fixture.TaskUploadTests.count

    def setUp(self):
        fixture.TaskUploadTests.setUp(self)

    def pause_at(self, operation):
        self.prepare()

        def halt(op, part):
            if op == operation:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.run_upload(checkpoint_hook=halt)
        self.task = Task(self.root, self.task.job_id)

    def check_get_only(self, explicit):
        self.pause_at("commit")
        self.cloud.free = 0
        old = list(self.cloud.events)
        requests = []
        exchange = fixture.MemoryAPI.exchange

        def read_only(client, request):
            self.assertEqual(request.method, "GET")
            self.assertFalse(request.url.endswith("/api/quota"))
            requests.append(request.params.get("method", request.purpose))
            return exchange(client, request)

        with (
            patch.object(fixture.MemoryAPI, "exchange", read_only),
            patch.object(self.codec, "available_memory", return_value=0) as memory,
        ):
            result = self.run_upload(readback_only=explicit)
        memory.assert_not_called()
        self.assertEqual(requests, ["uinfo", "filemetas", "filemetas", "readback"])
        self.assertEqual(self.cloud.events, old + ["readback"])
        self.assertEqual(result["status"], "test_cloud_verified")
        self.assertFalse(result["cloud_verified"] or result["delivered"])

    def test_explicit_readback_with_full_account(self):
        self.check_get_only(True)

    def test_normal_resume_switches_to_read_only_after_commit(self):
        self.check_get_only(False)

    def test_account_mismatch_stops_before_metadata(self):
        self.pause_at("commit")
        calls = []

        def other_account(client, req):
            calls.append(req.params["method"])
            return fixture.reply({"errno": 0, "uk": 43, "vip_type": 2})

        with patch.object(fixture.MemoryAPI, "exchange", other_account):
            with self.assertRaisesRegex(StageFailure, "protocol_identity_mismatch"):
                self.run_upload()
        self.assertEqual(calls, ["uinfo"])
        self.assertEqual(self.count("readback"), 0)

    def test_readback_failure_still_rejects_damaged_content_with_full_account(self):
        self.pause_at("commit")
        self.cloud.free = 0
        self.cloud.corrupt_readback = True
        with self.assertRaisesRegex(StageFailure, "readback_hash_or_length_mismatch"):
            self.run_upload(readback_only=True)
        self.assertEqual(self.task.view()["files"][0]["phase"], "uploading")
        self.cloud.corrupt_readback = False
        self.assertEqual(self.run_upload()["status"], "test_cloud_verified")
        self.assertEqual(self.count("commit"), 1)

    def test_uncommitted_resume_still_needs_upload_quota(self):
        self.pause_at("part")
        self.cloud.free = 0
        with self.assertRaisesRegex(StageFailure, "quota_insufficient"):
            self.run_upload()
        self.assertEqual(self.count("commit"), 0)
        self.cloud.free = len(self.data["fixture.fna"])
        self.assertEqual(self.run_upload()["status"], "test_cloud_verified")
        self.assertEqual(self.count("part:0"), 1)

    def test_server_skipped_part_never_requires_a_fabricated_receipt(self):
        self.data = {"fixture.fna": b"x" * (4 * 1024**2) + b"z"}
        self.configure()
        self.cloud.required = [1]
        self.pause_at("commit")
        self.cloud.free = 0
        self.assertEqual(self.run_upload()["status"], "test_cloud_verified")
        self.assertEqual(self.count("part:0"), 0)
        self.assertEqual(self.count("part:1"), 1)
        from fast_transfer.workflow import digest
        with self.task.locked() as db:
            session = json.loads(db.execute(
                "SELECT receipt FROM operations WHERE operation='precreate'").fetchone()[0])
            verified = json.loads(db.execute("SELECT receipt FROM verifications").fetchone()[0])
            self.assertEqual(verified["session_sha256"], digest(session))

    def assert_invalid_without_backend(self, **options):
        old = list(self.cloud.events)
        calls = self.factory_calls
        with self.assertRaisesRegex(StageFailure, "task_upload_state_invalid"):
            self.run_upload(**options)
        self.assertEqual(self.factory_calls, calls)
        self.assertEqual(self.cloud.events, old)
        self.assertEqual(self.task.view()["unknown_operations"], 0)

    def test_missing_directory_cannot_trigger_recreation_even_in_normal_mode(self):
        self.pause_at("commit")
        with self.task.locked() as db, db:
            db.execute("DELETE FROM operations WHERE operation='directory'")
        self.assert_invalid_without_backend(readback_only=True)
        self.assert_invalid_without_backend()

    def test_missing_precreate_cannot_start_another_session(self):
        self.pause_at("part")
        with self.task.locked() as db, db:
            db.execute("DELETE FROM operations WHERE operation='precreate'")
        self.assert_invalid_without_backend()

    def test_missing_required_part_cannot_be_verified_as_committed(self):
        self.pause_at("commit")
        with self.task.locked() as db, db:
            db.execute("DELETE FROM operations WHERE operation='part'")
        self.assert_invalid_without_backend()

    def test_changed_part_receipt_is_rejected_before_readback(self):
        self.pause_at("commit")
        with self.task.locked() as db, db:
            raw = db.execute("SELECT receipt FROM operations WHERE operation='part'").fetchone()[0]
        for change in ({"part": False}, {"bytes": 1}, {"md5": "0" * 32}):
            with self.subTest(change=change), self.task.locked() as db, db:
                receipt = {**json.loads(raw), **change}
                db.execute(
                    "UPDATE operations SET receipt=? WHERE operation='part'", (json.dumps(receipt),)
                )
            self.assert_invalid_without_backend(readback_only=True)

    def test_boolean_commit_size_cannot_stand_in_for_one_byte(self):
        self.data = {"fixture.fna": b"x"}
        self.configure()
        self.pause_at("commit")
        with self.task.locked() as db, db:
            raw = db.execute("SELECT receipt FROM operations WHERE operation='commit'").fetchone()[
                0
            ]
            receipt = {**json.loads(raw), "size": True}
            db.execute(
                "UPDATE operations SET receipt=? WHERE operation='commit'", (json.dumps(receipt),)
            )
        self.assert_invalid_without_backend(readback_only=True)
