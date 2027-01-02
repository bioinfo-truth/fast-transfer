"""Crash and byte-integrity checks across the periodic sweeper and real queue."""

from datetime import datetime, timezone
import gzip
import json
import os
import unittest
from unittest.mock import Mock, patch

import test_ft_account as shared
from ft_public_worker import identity, InputProblem
import ft_cleanup as gc
from ft_recovery import park_proof


class Expiry(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.enterContext(patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="1"))
        self.job = identity(env.first)
        self.path = env.root / (self.job + ".json")
        self.data = env.root / "incoming" / ("r2-" + self.job) / "data.part"
        self.created = datetime.fromtimestamp(env.now, timezone.utc)
        self.cloud = env.cloud
        self.cloud.list_objects_v2 = self.objects

    def objects(self, Bucket, Prefix):
        return dict(
            IsTruncated=False,
            Contents=[
                dict(
                    Key=key, ETag=obj["ETag"], Size=obj["ContentLength"], LastModified=self.created
                )
                for key, obj in self.cloud.objects.items()
                if key.startswith(Prefix)
            ],
        )

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def state(self):
        return json.loads(self.path.read_bytes())

    def age(self):
        os.utime(self.path, (self.env.now, self.env.now))
        self.env.now += 3601

    def sweep(self):
        gc.sweep(self.env.root, lambda: (self.cloud, "test"), self.env.now, daily=True)

    def interrupt(self, *, parked=False, second_window=False):
        env = self.env
        if second_window:
            env.files[env.first] = gzip.compress(
                b"a" * (27 * shared.dyn.Mi), compresslevel=0, mtime=0
            )
            env.configure()
        env.register()

        def interrupt(role, request):
            if request["op"] == "sink" and (not second_window or request["pos"]):
                if parked:
                    raise InputProblem("receiver-space")
                env.rpc(role, request)
                raise TimeoutError()
            return env.rpc(role, request)

        with (
            patch.object(shared.cli, "rpc", side_effect=interrupt),
            self.assertRaises(InputProblem if parked else TimeoutError),
        ):
            env.submit(env.first)
        self.assertEqual(self.state()["event"], "receiver-backoff" if parked else "object-bound")
        self.age()

    def corrupt(self):
        with self.data.open("r+b") as file:
            last = file.seek(-1, 2)
            value = file.read(1)
            file.seek(last)
            file.write(bytes([value[0] ^ 1]))

    def test_legacy_receiver_digest_alone_does_not_advance_expired_window(self):
        self.interrupt()
        self.sweep()
        before = self.state()

        def legacy(role, q):
            self.assertEqual(q["op"], "space")
            reply = self.env.rpc(role, q)
            reply.pop("verified_tail", None)
            return reply

        with (
            patch.object(shared.cli, "rpc", side_effect=legacy),
            self.assertRaisesRegex(InputProblem, "expired-offset"),
        ):
            self.env.submit(self.env.first)
        after = self.state()
        self.assertEqual(after["pos"], 0)
        self.assertEqual(after["expired_window"], before["expired_window"])
        self.assertNotIn("record", after)

    def test_tamper_detected_before_checkpoint_commit(self):
        self.interrupt()
        self.sweep()
        self.corrupt()
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.assertEqual(self.state()["pos"], 0)
        self.assertIn("expired_window", self.state())
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_previous_verified_window_checked_before_replacing_expired_object(self):
        self.interrupt(parked=True, second_window=True)
        self.sweep()
        self.corrupt()
        self.assertGreater(self.state()["pos"], 0)
        writes = list(self.cloud.puts)
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.assertEqual(self.cloud.puts, writes)
        self.assertFalse(self.cloud.uploads or self.cloud.objects)
        self.assertIn("expired_window", self.state())

    def test_restart_after_reconciling_preserves_exactly_one_receipt(self):
        self.interrupt()
        self.sweep()
        save = shared.cli.save

        def crash(path, record):
            save(path, record)
            if record.get("event") == "checkpoint-reconciled":
                raise SystemExit(73)

        with patch.object(shared.cli, "save", side_effect=crash), self.assertRaises(SystemExit):
            self.env.submit(self.env.first)
        self.assertEqual(len(self.state()["windows"]), 1)
        with patch.object(shared.worker, "endpoint") as network:
            receipt = self.env.submit(self.env.first)
            self.assertEqual(receipt["state"], "complete")
            self.assertEqual(receipt, self.env.submit(self.env.first))
            network.assert_not_called()
        self.assertEqual(len(self.state()["windows"]), 1)
        self.assertFalse(self.cloud.objects)

    def interrupted_release(self, parked):
        env = self.env
        self.interrupt(parked=parked)
        before = self.ledger()
        save = gc.save

        def crash(path, record):
            if path == env.ledger and not record["active"] and not record["retained"]:
                raise OSError()
            save(path, record)

        with (
            patch.object(gc, "save", side_effect=crash),
            self.assertRaisesRegex(InputProblem, "review-required"),
        ):
            self.sweep()
        self.assertEqual(self.state()["event"], "relay-expired")
        self.assertFalse(self.cloud.objects)
        charged = self.ledger()
        self.assertEqual(charged["a"], before["a"] - 6)
        self.assertEqual(charged["b"], before["b"] - 1)
        self.assertEqual(charged["projects"], before["projects"])
        state = self.path.read_bytes()
        with patch.object(shared.cli, "rpc") as rpc:
            status = env.budget(env.first)
            self.assertEqual(status["reason"], "cleanup-release-pending")
            self.assertEqual(status["recovery"], "wait-for-cleanup")
            with self.assertRaisesRegex(PermissionError, "cleanup-release-pending"):
                env.submit(env.first)
            with self.assertRaisesRegex(InputProblem, "cleanup-release-pending"):
                shared.cli.transfer(env.first, None, "relay", claim=env.claim[env.first])
            rpc.assert_not_called()
        self.assertEqual(self.path.read_bytes(), state)
        self.assertEqual(self.ledger(), charged)
        self.sweep()
        after = self.ledger()
        self.assertIsNone(after["active"])
        self.assertEqual(after["retained"], {})
        self.assertEqual(after["peak"], after["gross_peak"])
        self.assertEqual(after["a"], charged["a"] - 2)
        self.assertEqual(after["projects"], before["projects"])
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_reentry_between_expiry_and_active_slot_release(self):
        self.interrupted_release(False)

    def test_reentry_between_expiry_and_parked_charge_release(self):
        self.interrupted_release(True)

    def test_lost_publish_reply_after_expiry_only_rechecks_published_file(self):
        self.interrupt()
        self.sweep()
        env = self.env

        def lose(role, q):
            reply = env.rpc(role, q)
            if q["op"] == "finish":
                raise TimeoutError()
            return reply

        with patch.object(shared.cli, "rpc", side_effect=lose), self.assertRaises(TimeoutError):
            env.submit(env.first)
        self.assertEqual(self.state()["event"], "checkpoint-reconciled")
        with (
            patch.object(shared.worker, "endpoint") as network,
            patch.object(os, "link") as publish,
        ):
            self.assertEqual(env.submit(env.first)["state"], "complete")
            network.assert_not_called()
            publish.assert_not_called()

    def test_changed_project_approval_protects_object(self):
        self.interrupt(parked=True)
        state = self.state()
        state["approval"] = list(self.env.claim[self.env.second])
        gc.save(self.path, state)
        os.utime(self.path, (self.created.timestamp(),) * 2)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.sweep()
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertTrue(self.cloud.objects)

    def test_retained_object_version_cannot_be_overridden_by_matching_head(self):
        self.interrupt(parked=True)
        state = self.state()
        state["window"]["etag"] = "replacement"
        next(iter(self.cloud.objects.values()))["ETag"] = "replacement"
        gc.save(self.path, state)
        os.utime(self.path, (self.created.timestamp(),) * 2)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.sweep()
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertTrue(self.cloud.objects)

    def park_upload(self):
        env = self.env
        env.register()
        env.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            env.submit(env.first)
        env.interrupt = False
        self.age()
        (self.key,) = self.cloud.uploads
        self.cloud.list_multipart_uploads = Mock(
            side_effect=lambda **kw: dict(
                IsTruncated=False,
                Uploads=[
                    dict(
                        Key=self.key,
                        UploadId="alternate",
                        Initiated=self.created,
                        StorageClass="STANDARD",
                    )
                ]
                if self.cloud.uploads
                else [],
            )
        )
        self.cloud.list_parts = Mock(side_effect=self.parts)

    def parts(self, Key, UploadId, **kw):
        return dict(
            Key=Key,
            UploadId=UploadId,
            IsTruncated=False,
            Parts=[dict(row) for row in self.cloud.uploads[Key][1].values()],
        )

    def test_conflicting_handle_protects_parked_upload(self):
        self.park_upload()

        def different(**kw):
            page = self.parts(**kw)
            if kw["UploadId"] == "alternate":
                page["Parts"][0]["ETag"] = '"' + "f" * 32 + '"'
            return page

        self.cloud.list_parts.side_effect = different
        self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertEqual(self.state()["event"], "source-backoff")

    def test_incomplete_handle_echo_is_insufficient(self):
        self.park_upload()

        def no_echo(**kw):
            page = self.parts(**kw)
            page.pop("UploadId")
            return page

        self.cloud.list_parts.side_effect = no_echo
        self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.assertIn(self.job, self.ledger()["retained"])

    def test_expired_parked_upload_uses_original_handle_and_preserves_other_project(self):
        self.park_upload()
        before = self.ledger()
        self.sweep()
        self.assertEqual(
            [c.kwargs["UploadId"] for c in self.cloud.list_parts.call_args_list],
            [self.key, "alternate", self.key],
        )
        self.assertEqual(self.cloud.aborts, [self.key])
        self.assertFalse(self.cloud.uploads)
        after = self.ledger()
        self.assertEqual(after["a"], before["a"] - 9)
        self.assertEqual(after["projects"], before["projects"])
        self.assertEqual(after["peak"], after["gross_peak"])
        self.assertEqual(self.state()["event"], "relay-expired")
        self.assertEqual(self.state()["pos"], 0)
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")

    def test_recent_part_keeps_old_upload_until_retention_elapses(self):
        self.park_upload()
        self.cloud.uploads[self.key][1][1]["LastModified"] = datetime.fromtimestamp(
            self.env.now, timezone.utc
        )
        listing = self.cloud.list_multipart_uploads.side_effect
        for identifier in (self.key, "alternate"):

            def alias(**kw):
                page = listing(**kw)
                if page["Uploads"]:
                    page["Uploads"][0]["UploadId"] = identifier
                return page

            self.cloud.list_multipart_uploads.side_effect = alias
            self.sweep()
            self.assertFalse(self.cloud.aborts)
            self.assertIn(self.job, self.ledger()["retained"])
        self.env.now += 3601
        self.sweep()
        self.assertEqual(self.cloud.aborts, [self.key])
        self.assertFalse(self.ledger()["retained"])

    def test_untimed_new_part_cannot_be_aged_from_the_upload_creation(self):
        self.park_upload()
        parts = self.cloud.uploads[self.key][1]
        parts[2] = dict(
            PartNumber=2,
            Size=len(self.env.files[self.env.first]) - parts[1]["Size"],
            ETag='"' + "a" * 32 + '"',
        )
        self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.assertIn(self.job, self.ledger()["retained"])

    def test_account_without_confirmation_allowance_never_starts_abort(self):
        self.park_upload()
        grant = self.ledger()
        grant["a"] = 8
        gc.save(self.env.ledger, grant)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertEqual(self.ledger()["a"], 1)
        self.assertEqual(self.ledger()["projects"], grant["projects"])

    def test_ambiguous_etag_list_never_authorizes_conditional_delete(self):
        self.interrupt()
        state = self.state()
        tag = '"old","new"'
        state["window"]["etag"] = tag
        next(iter(self.cloud.objects.values()))["ETag"] = tag
        gc.save(self.path, state)
        os.utime(self.path, (self.created.timestamp(),) * 2)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.sweep()
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertTrue(self.cloud.objects)

    def test_late_dated_part_blocks_both_dispatch_and_periodic_abort(self):
        # Allow two retention intervals plus the full 30-minute capability lifetime.
        self.env.snapshot["valid_until"] += 3600
        self.park_upload()
        parts = self.cloud.uploads[self.key][1]
        parts[2] = dict(
            PartNumber=2,
            Size=len(self.env.files[self.env.first]) - parts[1]["Size"],
            LastModified=self.created,
            ETag='"' + "c" * 32 + '"',
        )
        retained = self.ledger()["retained"]
        with self.assertRaisesRegex(InputProblem, "late-part"):
            self.env.submit(self.env.first)
        self.age()
        self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.assertEqual(self.ledger()["retained"], retained)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.state()["failure"]["reason"], "late-part")
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def change_upload(self):
        self.park_upload()
        row = self.state()
        self.assertNotEqual(row["window"]["upload"], "alternate")
        row["window"]["upload"] = "alternate"
        gc.save(self.path, row)
        os.utime(self.path, (self.created.timestamp(),) * 2)

    def test_changed_upload_cannot_replace_original_for_abort(self):
        self.change_upload()
        before = self.ledger()
        with (
            patch.object(self.cloud, "abort_multipart_upload", wraps=self.cloud.abort_multipart_upload) as abort,
            self.assertRaisesRegex(InputProblem, "review-required"),
        ):
            self.sweep()
        abort.assert_not_called()
        self.cloud.list_parts.assert_not_called()
        self.assertEqual(self.ledger()["retained"], before["retained"])
        self.assertIn("window", self.state())

    def test_changed_upload_stops_before_dispatch_and_does_not_block_peer(self):
        self.change_upload()
        env = self.env
        before = self.ledger()
        with patch.object(shared.cli, "rpc") as rpc:
            self.assertEqual(env.budget(env.first)["reason"], "retained-binding")
            with self.assertRaisesRegex(PermissionError, "retained-binding"):
                env.submit(env.first)
            with self.assertRaisesRegex(InputProblem, "retained-binding"):
                shared.cli.transfer(env.first, None, "relay", claim=env.claim[env.first])
            rpc.assert_not_called()
        self.cloud.list_parts.assert_not_called()
        self.assertEqual(self.ledger(), before)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_missing_parked_journal_never_probes_or_creates_a_new_job(self):
        self.park_upload()
        self.path.unlink()
        self.check_missing_journal()
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_missing_active_journal_never_probes_or_creates_a_new_job(self):
        self.interrupt()
        self.path.unlink()
        self.check_missing_journal()
        self.assertEqual(self.env.budget(self.env.second)["reason"], "reservation-busy")

    def check_missing_journal(self):
        env = self.env
        before = self.ledger()
        with patch.object(shared.cli, "rpc") as rpc:
            self.assertEqual(env.budget(env.first)["reason"], "lost-checkpoint")
            with self.assertRaisesRegex(PermissionError, "lost-checkpoint"):
                env.submit(env.first)
            with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
                shared.cli.transfer(env.first, None, "relay", claim=env.claim[env.first])
            rpc.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.ledger(), before)

    def test_ledger_detects_missing_or_recomputed_journal_proof(self):
        self.change_upload()
        snapshot = self.path.read_bytes()
        before = self.ledger()["retained"]
        for change in ("drop", "recompute"):
            with self.subTest(change=change):
                row = json.loads(snapshot)
                intent = row["window"].pop("park_intent")
                if change == "recompute":
                    intent["proof"] = park_proof(row, row["event"], intent["bytes"])
                    row["window"]["park_intent"] = intent
                gc.save(self.path, row)
                os.utime(self.path, (self.created.timestamp(),) * 2)
                with self.assertRaisesRegex(InputProblem, "review-required"):
                    self.sweep()
                self.assertEqual(self.env.budget(self.env.first)["reason"], "retained-binding")
                self.assertFalse(self.cloud.aborts)
                self.assertEqual(self.ledger()["retained"], before)

    def test_older_ledger_checks_intent_and_preserves_valid_original_handle(self):
        self.park_upload()
        before = self.ledger()
        before["retained"][self.job].pop("park_proof")
        gc.save(self.env.ledger, before)
        row = self.state()
        row["window"]["upload"] = "alternate"
        gc.save(self.path, row)
        self.assertEqual(self.env.budget(self.env.first)["reason"], "retained-binding")
        row["window"]["upload"] = self.key
        gc.save(self.path, row)
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.cloud.created, [self.key])

    def test_later_source_rejection_does_not_prevent_aged_upload_cleanup(self):
        self.env.snapshot["valid_until"] += 3600
        self.park_upload()
        with patch.object(shared.cli, "rpc", side_effect=InputProblem("source-access-denied")):
            with self.assertRaisesRegex(InputProblem, "source-access-denied"):
                self.env.submit(self.env.first)
        self.assertEqual(self.state()["event"], "source-blocked")
        self.age()
        self.sweep()
        self.assertEqual(self.cloud.aborts, [self.key])
        self.assertFalse(self.ledger()["retained"])
        self.assertEqual(self.state()["failure"]["reason"], "source-access-denied")
        self.assertEqual(self.state()["event"], "relay-expired")

    def test_rolled_back_ledger_cannot_authorize_parked_upload_cleanup(self):
        self.park_upload()
        grant = self.ledger()
        grant["peak"] += grant["retained"].pop(self.job)["bytes"]
        gc.save(self.env.ledger, grant)
        self.assertEqual(self.env.budget(self.env.first)["reason"], "retained-binding")
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.sweep()
        self.assertFalse(self.cloud.aborts)
        self.cloud.list_parts.assert_not_called()
        self.assertEqual(self.state()["event"], "source-backoff")
