"""Offline operator-only reconciliation with a real journal and shared lock."""

from datetime import datetime, timezone, timedelta
import fcntl
import hashlib
import json
import time
import unittest
from unittest.mock import Mock, patch

import test_ft_recovery as harness
import ft_dynamic as dyn
from ft_public_worker import identity, InputProblem
import ft_reconcile_empty as audit


class TimeoutAudit(unittest.TestCase):
    def setUp(self):
        # Reuse the real controller harness without duplicating its test cases.
        self.env = harness.Recovery()
        self.addCleanup(self.env.doCleanups)
        self.env.size_a = 512 * dyn.Mi
        self.env.setUp()
        self.a = self.env.a
        self.n = identity(self.a)
        self.path = self.env.root / (self.n + ".json")
        self.store = self.env.store
        self.gate = Mock(return_value=True)
        self.enterContext(patch.object(time, "monotonic", side_effect=lambda: self.env.now))
        # Simulate a response from a worker which did not specify the failure stage.
        original_rpc = self.env.rpc

        def timeout(role, q):
            if q["op"] == "send" and q["pos"]:
                return dict(error="TimeoutError")
            return original_rpc(role, q)

        with patch.object(self.env, "rpc", side_effect=timeout):
            with self.assertRaisesRegex(InputProblem, "TimeoutError"):
                self.env.run_job(self.a)
        self.pos = 256 * dyn.Mi
        self.key = self.store.created[-1]
        self.raw = self.path.read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.client = Mock(return_value=(self.store, "fixture"))
        self.store.list_objects_v2 = Mock(return_value=dict(IsTruncated=False))
        self.listed = dict(
            Key=self.key,
            UploadId="listed",
            Initiated=datetime.fromtimestamp(self.env.now, timezone.utc),
            StorageClass="STANDARD",
        )
        self.page = dict(IsTruncated=False, Uploads=[self.listed])
        self.store.list_multipart_uploads = Mock(return_value=self.page)
        self.parts = dict(IsTruncated=False, Key=self.key, UploadId=self.key)
        self.real_list = self.store.list_parts
        self.store.list_parts = Mock(
            side_effect=lambda **kw: dict(self.parts, UploadId=kw["UploadId"])
        )

        def probe(role, q):
            self.assertIn((role, q["op"]), [("sink", "space"), ("window", "probe")])
            response = original_rpc(role, q)
            if q["op"] == "space":
                response["last"] = "b" * 64
            return response

        self.probe = Mock(side_effect=probe)
        self.env.advance(2101)
        self.initial = self.env.grant()

    def parked(self):
        return audit.park_expired_empty(
            self.n, self.digest, gate=self.gate, rpc=self.probe, client=self.client
        )

    def assert_held(self):
        self.assertEqual(self.env.grant()["active"], self.n)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertFalse(self.store.aborts)
        self.assertFalse(self.env.delivered)
        self.assertEqual(len(self.store.created), 2)

    def test_only_two_confirmations_allow_original_handle_to_resume(self):
        result = self.parked()
        self.assertEqual(result["offset"], self.pos)
        self.assertEqual(result["retained"], 256 * dyn.Mi)
        after = self.env.grant()
        self.assertIsNone(after["active"])
        self.assertEqual(after["peak"] + 256 * dyn.Mi, self.initial["peak"])
        self.assertEqual(after["a"], self.initial["a"] - 10)
        self.assertEqual(after["b"], self.initial["b"])
        self.assertEqual(self.store.list_parts.call_count, 6)
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(
            json.loads(self.path.read_bytes())["reconciliations"][0]["requested"], [1, 2, 3, 4]
        )
        with self.assertRaisesRegex(InputProblem, "journal-changed"):
            self.parked()
        self.store.list_parts = self.real_list
        # Another job can run without reusing the held upload's allowance.
        self.env.run_job(self.env.b)
        self.env.run_job(self.a)
        self.assertEqual(len(self.store.created), 3)
        self.assertEqual(self.env.delivered, [self.env.b, self.a])
        self.assertEqual(self.env.grant()["peak"], self.initial["peak"])
        self.assertFalse(self.store.aborts)

    def test_receiver_metadata_without_tail_proof_is_insufficient(self):
        self.probe.side_effect = lambda *_: dict(offset=self.pos, space=10**9, last="b" * 64)
        with self.assertRaisesRegex(InputProblem, "checkpoint-changed"):
            self.parked()
        self.assertEqual(self.probe.call_count, 1)
        self.assert_held()

    def test_late_part_after_parking_blocks_new_writes_and_keeps_charge(self):
        self.parked()
        before = self.env.grant()
        writes = list(self.store.puts)
        self.store.list_parts.side_effect = None
        self.store.list_parts.return_value = dict(
            self.parts, Parts=[dict(PartNumber=1, Size=64 * dyn.Mi, ETag='"' + "c" * 32 + '"')]
        )
        with self.assertRaisesRegex(InputProblem, "late-part"):
            self.env.run_job(self.a)
        self.assertEqual(self.env.grant()["retained"], before["retained"])
        self.assertIsNone(self.env.grant()["active"])
        self.assertEqual(self.store.puts, writes)
        self.assertFalse(self.store.aborts)

    def test_no_proof_from_partial_inventory(self):
        self.store.list_multipart_uploads.return_value = dict(self.page, IsTruncated=True)
        with self.assertRaisesRegex(InputProblem, "generation-conflict"):
            self.parked()
        self.assert_held()

    def test_no_proof_from_aggregate_object(self):
        self.store.list_objects_v2.return_value = dict(
            IsTruncated=False, Contents=[dict(Key=self.key)]
        )
        with self.assertRaisesRegex(InputProblem, "object-or-incomplete"):
            self.parked()
        self.assert_held()

    def test_clock_jump_is_not_a_second_observation(self):
        with patch.object(time, "sleep"):
            with self.assertRaisesRegex(InputProblem, "clock-change"):
                self.parked()
        self.assert_held()

    def test_reject_live_signature_and_busy_lock_before_network(self):
        with (self.env.root / "window.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.parked()
        self.env.advance(-120)
        with self.assertRaisesRegex(InputProblem, "capability-live"):
            self.parked()
        self.client.assert_not_called()
        self.assert_held()

    def test_late_part_preserves_inflight_evidence(self):
        self.store.list_parts.side_effect = [
            self.parts,
            dict(self.parts, UploadId="listed"),
            self.parts,
            self.parts,
            dict(self.parts, UploadId="listed"),
            dict(self.parts, Parts=[{"PartNumber": 1}]),
        ]
        with self.assertRaisesRegex(InputProblem, "parts-or-incomplete"):
            self.parked()
        self.assert_held()

    def test_expired_grant_prohibits_inventory(self):
        self.env.advance(7200)
        with self.assertRaisesRegex(InputProblem, "budget-expired"):
            self.parked()
        self.client.assert_not_called()
        self.assert_held()

    def test_changed_generation_is_not_admitted(self):
        self.store.list_multipart_uploads.side_effect = [
            self.page,
            dict(
                IsTruncated=False,
                Uploads=[
                    dict(self.listed, Initiated=self.listed["Initiated"] + timedelta(seconds=1))
                ],
            ),
        ]
        with self.assertRaisesRegex(InputProblem, "generation-binding"):
            self.parked()
        self.assert_held()

    def test_different_listed_ids_same_generation_verified_twice(self):
        self.store.list_multipart_uploads.side_effect = [
            self.page,
            dict(IsTruncated=False, Uploads=[dict(self.listed, UploadId="another")]),
        ]
        self.parked()
        self.assertEqual(
            [c.kwargs["UploadId"] for c in self.store.list_parts.call_args_list],
            [self.key, "listed", self.key, self.key, "another", self.key],
        )
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record["window"]["upload"], self.key)
        self.assertEqual(len(set(record["reconciliations"][-1]["listed_id_digests"])), 2)
        self.assertFalse(self.store.aborts)

    def test_inconsistent_timestamps_within_create_interval_stop(self):
        d = json.loads(self.raw)
        d["history"][-3][1] -= 1
        self.raw = json.dumps(d).encode()
        self.path.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.store.list_multipart_uploads.side_effect = [
            self.page,
            dict(
                IsTruncated=False,
                Uploads=[
                    dict(
                        self.listed, Initiated=self.listed["Initiated"] - timedelta(milliseconds=1)
                    )
                ],
            ),
        ]
        with self.assertRaisesRegex(InputProblem, "generation-changed"):
            self.parked()
        self.assert_held()

    def test_unverified_alias_stops(self):
        self.store.list_parts.side_effect = [self.parts, self.parts]
        with self.assertRaisesRegex(InputProblem, "parts-or-incomplete"):
            self.parked()
        self.assert_held()

    def test_storage_class_or_missing_initiation_stops(self):
        for change in (dict(Initiated=None), dict(StorageClass="OTHER")):
            with self.subTest(change=change):
                self.store.list_multipart_uploads.return_value = dict(
                    IsTruncated=False, Uploads=[dict(self.listed, **change)]
                )
                with self.assertRaisesRegex(InputProblem, "generation-binding"):
                    self.parked()
                self.assert_held()

    def test_source_changed_keeps_original_evidence(self):
        self.env.changed = True
        with self.assertRaisesRegex(InputProblem, "probe-or-version"):
            self.parked()
        self.assert_held()

    def test_sink_disagreement_never_probes_or_resumes(self):
        self.env.offsets[self.a] = 0
        with self.assertRaisesRegex(InputProblem, "offset-or-space"):
            self.parked()
        self.assertEqual(self.probe.call_count, 1)
        self.assert_held()

    def test_restart_after_debit_no_double_charge(self):
        with patch.object(audit, "save", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.parked()
        after = self.env.grant()
        self.parked()
        self.assertEqual(self.env.grant()["peak"], after["peak"])
        self.assertEqual(self.env.grant()["a"], after["a"] - 10)

    def test_audited_empty_handle_cannot_be_replaced_after_debit(self):
        self.parked()
        held = self.env.grant()
        state = json.loads(self.path.read_bytes())
        state["window"]["upload"] = "listed"
        harness.save(self.path, state)
        self.store.list_parts.reset_mock()
        self.assertEqual(dyn.reservation_status(self.n)["reason"], "retained-binding")
        with self.assertRaisesRegex(InputProblem, "retained-binding"):
            self.env.run_job(self.a)
        self.store.list_parts.assert_not_called()
        self.assertEqual(self.env.grant(), held)

    def test_legacy_interrupted_empty_audit_upgrades_without_double_charge(self):
        with patch.object(audit, "save", side_effect=OSError()), self.assertRaises(OSError):
            self.parked()
        held = self.env.grant()
        held["retained"][self.n].pop("audited_prefix")
        harness.save(self.env.root / "allowance.json", held)
        self.parked()
        after = self.env.grant()
        self.assertEqual(held["peak"], after["peak"])
        self.assertEqual(held["a"] - 10, after["a"])
        self.assertEqual(
            after["retained"][self.n]["audited_prefix"],
            json.loads(self.path.read_bytes())["window"]["audited_prefix"],
        )
        self.assertTrue(dyn.reservation_status(self.n)["allowed"])

    def test_permission_revoked_during_audit(self):
        self.gate.side_effect = [True, False]
        with self.assertRaisesRegex(InputProblem, "operator-check"):
            self.parked()
        self.assert_held()


class AccountAudit(unittest.TestCase):
    def test_timeout_reconciliation_requires_original_claim_and_debits_both_ledgers(self):
        import test_ft_account as shared

        env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.register()
        job = identity(env.first)
        with (
            patch.object(shared.worker, "send", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            env.submit(env.first)
        raw = (env.root / (job + ".json")).read_bytes()
        env.now += 2101
        key = env.cloud.created[0]
        client = Mock(return_value=(env.cloud, "test"))

        def park(claim):
            return audit.park_expired_empty(
                job,
                hashlib.sha256(raw).hexdigest(),
                claim=claim,
                gate=lambda: True,
                rpc=env.rpc,
                client=client,
            )

        before = json.loads(env.ledger.read_bytes())
        for claim in (None, env.claim[env.second], ("alpha", "approved-alpha", "0" * 64)):
            with self.assertRaisesRegex(InputProblem, "not-reserved"):
                park(claim)
        client.assert_not_called()
        self.assertEqual(json.loads(env.ledger.read_bytes()), before)
        env.cloud.list_objects_v2 = Mock(return_value=dict(IsTruncated=False))
        opened = datetime.fromtimestamp(json.loads(raw)["history"][-2][1], timezone.utc)
        env.cloud.list_multipart_uploads = Mock(
            return_value=dict(
                IsTruncated=False,
                Uploads=[dict(Key=key, UploadId=key, Initiated=opened, StorageClass="STANDARD")],
            )
        )
        with (
            patch.object(
                env.cloud, "list_parts", return_value=dict(Key=key, UploadId=key, IsTruncated=False)
            ),
            patch.object(time, "monotonic", side_effect=lambda: env.now),
            patch.object(
                time, "sleep", side_effect=lambda seconds: setattr(env, "now", env.now + seconds)
            ),
        ):
            self.assertTrue(park(env.claim[env.first])["verified_empty"])
        after = json.loads(env.ledger.read_bytes())
        self.assertEqual(after["a"], before["a"] - 10)
        self.assertEqual(after["projects"]["alpha"]["a"], before["projects"]["alpha"]["a"] - 10)
        self.assertEqual(after["projects"]["beta"], before["projects"]["beta"])
        self.assertFalse(env.cloud.puts or env.cloud.aborts)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.assertEqual(env.cloud.created.count(key), 1)
