"""Restart after a partial upload with an unknown worker outcome, using local bytes."""

from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
import time
import unittest
from unittest.mock import Mock, patch

import test_ft_account as shared
import ft_reconcile_empty as audit
from ft_public_worker import InputProblem, identity


class PrefixAudit(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.job = identity(env.first)
        self.path = env.root / (self.job + ".json")
        self.cloud = env.cloud
        self.gate = Mock(return_value=True)
        self.client = Mock(return_value=(self.cloud, "test"))
        self.enterContext(patch.object(time, "monotonic", side_effect=lambda: env.now))
        self.enterContext(patch.object(time, "sleep", side_effect=self.advance))
        self.cloud.list_objects_v2 = Mock(return_value=dict(IsTruncated=False))
        original = self.cloud.list_parts

        self.opened = datetime.fromtimestamp(env.now, timezone.utc)
        self.listed = ["alias-1", "alias-2"]

        def upload_listing(Bucket, Prefix):
            return dict(
                IsTruncated=False,
                Uploads=[
                    dict(
                        Key=Prefix,
                        UploadId=self.listed.pop(0),
                        Initiated=self.opened,
                        StorageClass="STANDARD",
                    )
                ],
            )

        self.cloud.list_multipart_uploads = Mock(side_effect=upload_listing)

        def inventory(**kw):
            page = original(**dict(kw, UploadId=kw["Key"]))
            return dict(page, UploadId=kw["UploadId"])

        self.cloud.list_parts = Mock(side_effect=inventory)

    def advance(self, seconds):
        self.env.now += seconds

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def lost_response(self, cap, key):
        conn, path = self.env.endpoint(cap, key)
        conn.getresponse.side_effect = TimeoutError()
        return conn, path

    def partial(self, crash=False):
        env = self.env
        env.register()
        if crash:
            # The child owns both OS locks and the journal. Share only the
            # simulated store's durable bytes and metadata across the exit.
            obj, metadata = env.root / "part.bin", env.root / "store.json"
            pid = os.fork()
            if not pid:

                def crash_on_truncation(role, request):
                    try:
                        return env.rpc(role, request)
                    except InputProblem as exc:
                        if exc.code != "short-source":
                            raise
                        (key,) = self.cloud.created
                        obj.write_bytes(env.parts[key][1])
                        metadata.write_text(json.dumps(self.cloud.uploads))
                        os._exit(76)

                try:
                    env.interrupt = True
                    with patch.object(shared.cli, "rpc", side_effect=crash_on_truncation):
                        env.submit(env.first)
                finally:
                    os._exit(1)
            _, code = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(code), 76)
            ((key, (meta, rows)),) = json.loads(metadata.read_bytes()).items()
            self.cloud.created.append(key)
            self.cloud.puts.append((key, 1))
            self.cloud.uploads[key] = meta, {1: rows["1"]}
            env.parts[key] = {1: obj.read_bytes()}
        else:
            with (
                patch.object(shared.worker, "endpoint", side_effect=self.lost_response),
                self.assertRaisesRegex(InputProblem, "part-outcome-unknown"),
            ):
                env.submit(env.first)
        (self.key,) = self.cloud.created
        self.rows = self.cloud.uploads[self.key][1]
        self.tags = [self.rows[1]["ETag"]]
        self.raw = self.path.read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(json.loads(self.raw)["window"]["inflight"], [1, 2])
        self.assertEqual(self.ledger()["active"], self.job)
        self.advance(2101)
        self.cloud.list_parts.reset_mock()

    def park(self, **kw):
        self.listed = ["alias-1", "alias-2"]
        args = dict(
            etags=self.tags,
            gate=self.gate,
            client=self.client,
            rpc=self.env.rpc,
            claim=self.env.claim[self.env.first],
        )
        return audit.park_expired_prefix(self.job, self.digest, **{**args, **kw})

    def assert_fenced(self):
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertEqual(self.cloud.puts, [(self.key, 1)])
        self.assertFalse(self.cloud.aborts or self.cloud.objects)

    def test_exit_in_second_part_releases_slot_then_resumes_exact_upload(self):
        self.partial(crash=True)
        env = self.env
        before = self.ledger()
        with self.assertRaisesRegex(PermissionError, "part-outcome-unknown"):
            env.submit(env.first)
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        with patch.object(shared.worker, "endpoint") as network:
            result = self.park()
            network.assert_not_called()
        self.assertEqual(
            result, dict(offset=0, retained=len(env.files[env.first]), verified_parts=1)
        )
        self.assertEqual(
            [c.kwargs["UploadId"] for c in self.cloud.list_parts.call_args_list],
            [self.key, "alias-1", self.key, self.key, "alias-2", self.key],
        )
        after = self.ledger()
        self.assertIsNone(after["active"])
        self.assertEqual(after["peak"] + result["retained"], before["peak"])
        self.assertEqual(after["a"], before["a"] - 10)
        self.assertEqual(after["projects"]["alpha"]["a"], before["projects"]["alpha"]["a"] - 10)
        self.assertEqual(after["projects"]["beta"], before["projects"]["beta"])
        record = json.loads(self.path.read_bytes())
        self.assertEqual(record["pos"], 0)
        (evidence,) = record["reconciliations"]
        self.assertEqual(
            evidence["source_sha256"], hashlib.sha256(env.parts[self.key][1]).hexdigest()
        )
        self.assertEqual(evidence["requested"], [1, 2])
        self.assertEqual(len(set(evidence["listed_id_digests"])), 2)
        self.assertEqual(record["window"]["upload"], self.key)
        self.assertEqual(evidence["parts"], {"1": self.tags[0]})
        self.assertEqual(env.submit(env.second)["state"], "complete")
        done = env.submit(env.first)
        self.assertEqual(done["state"], "complete")
        self.assertEqual(done["size"], len(env.files[env.first]))
        self.assertEqual(done["sha256"], hashlib.sha256(env.files[env.first]).hexdigest())
        self.assertEqual(done["md5"], hashlib.md5(env.files[env.first]).hexdigest())
        self.assertTrue(done["gzip_verified"])
        self.assertEqual(env.submit(env.first), done)
        self.assertEqual(self.cloud.created.count(self.key), 1)
        self.assertEqual([i for k, i in self.cloud.puts if k == self.key], [1, 2])
        self.assertFalse(self.cloud.uploads or self.cloud.objects or self.cloud.aborts)
        self.assertEqual(self.ledger()["peak"], before["peak"])

    def test_explicit_unknown_put_requires_separate_prefix_approval(self):
        self.partial()
        with self.assertRaisesRegex(InputProblem, "not-reserved"):
            self.park(claim=self.env.claim[self.env.second])
        self.client.assert_not_called()
        with self.assertRaisesRegex(InputProblem, "parts-or-incomplete"):
            audit.park_expired_empty(
                self.job,
                self.digest,
                gate=self.gate,
                client=self.client,
                rpc=self.env.rpc,
                claim=self.env.claim[self.env.first],
            )
        self.assert_fenced()
        self.park()
        d = json.loads(self.path.read_bytes())
        self.assertNotIn("failure", d)
        self.assertEqual(d["reconciliations"][0]["prior_failure"]["reason"], "part-outcome-unknown")
        with self.assertRaisesRegex(InputProblem, "journal-changed"):
            self.park()
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.cloud.puts, [(self.key, 1), (self.key, 2)])

    def test_rejects_changed_source_bytes_with_unchanged_validator(self):
        self.partial()
        data = self.env.files[self.env.first]
        self.env.files[self.env.first] = b"x" + data[1:]
        with self.assertRaisesRegex(InputProblem, "part-changed"):
            self.park()
        self.assert_fenced()

    def test_changed_inventory_and_incomplete_evidence_do_not_clear_writes(self):
        self.partial()
        row = self.rows[1]
        for mutation, reason in [
            (dict(Size=float(row["Size"])), "part-inventory"),
            (dict(ETag='"' + "0" * 32 + '"'), "prefix-changed"),
            (dict(PartNumber=True), "part-inventory"),
        ]:
            self.rows[1] = dict(row, **mutation)
            with self.assertRaisesRegex(InputProblem, reason):
                self.park()
            self.assert_fenced()
        self.rows[1] = row

        def gate():
            if self.gate.call_count == 2:
                self.rows.clear()
            return True

        self.gate.side_effect = gate
        self.gate.reset_mock()
        with self.assertRaisesRegex(InputProblem, "prefix-changed"):
            self.park()
        self.assert_fenced()

    def test_late_part_after_parking_prevents_reissue_without_holding_slot(self):
        self.partial()
        self.park()
        charge = self.ledger()["retained"]
        self.rows[2] = dict(
            PartNumber=2,
            Size=len(self.env.files[self.env.first]) - self.rows[1]["Size"],
            ETag='"' + "a" * 32 + '"',
        )
        with self.assertRaisesRegex(InputProblem, "late-part"):
            self.env.submit(self.env.first)
        self.assertEqual(self.cloud.puts, [(self.key, 1)])
        self.assertEqual(self.ledger()["retained"], charge)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_cannot_change_reviewed_prefix_after_ledger_write(self):
        self.partial()
        with patch.object(audit, "save", side_effect=OSError()), self.assertRaises(OSError):
            self.park()
        debit = self.ledger()["peak"]
        with self.assertRaisesRegex(InputProblem, "not-bound"):
            self.park(etags=['"' + "0" * 32 + '"'])
        self.park()
        self.assertEqual(self.ledger()["peak"], debit)

    def test_lost_last_put_on_retry_preserves_first_receipt(self):
        self.partial()
        self.park()
        env = self.env
        with (
            patch.object(shared.worker, "endpoint", side_effect=self.lost_response),
            self.assertRaisesRegex(InputProblem, "part-outcome-unknown"),
        ):
            env.submit(env.first)
        self.raw = self.path.read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(json.loads(self.raw)["window"]["inflight"], [2])
        self.advance(2101)
        self.tags.append(self.rows[2]["ETag"])
        with self.assertRaisesRegex(InputProblem, "prefix-binding"):
            self.park(etags=['"' + "0" * 32 + '"', self.tags[1]])
        self.park()
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.assertEqual(self.cloud.puts, [(self.key, 1), (self.key, 2)])
        self.assertEqual(self.cloud.created, [self.key])

    def test_corrupt_checkpoint_after_audit_stops_before_reclaim(self):
        env = self.env
        env.files[env.first] = gzip.compress(b"a" * (27 * shared.dyn.Mi), compresslevel=0, mtime=0)
        env.configure()
        env.register()

        def lose_next_window(cap, key):
            if isinstance(cap, list) and not key.endswith("-0.bin"):
                return self.lost_response(cap, key)
            return env.endpoint(cap, key)

        with (
            patch.object(shared.worker, "endpoint", side_effect=lose_next_window),
            self.assertRaisesRegex(InputProblem, "part-outcome-unknown"),
        ):
            env.submit(env.first)
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(len(self.cloud.created), 2)
        self.key = self.cloud.created[-1]
        self.tags = [self.cloud.uploads[self.key][1][1]["ETag"]]
        self.advance(2101)
        self.assertGreater(self.park()["offset"], 0)
        charge = self.ledger()["retained"]
        writes = list(self.cloud.puts)
        with (env.root / "incoming" / ("r2-" + self.job) / "data.part").open("r+b") as data:
            data.seek(-1, 2)
            last = data.read(1)[0]
            data.seek(-1, 2)
            data.write(bytes([last ^ 1]))
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            env.submit(env.first)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["retained"], charge)
        self.assertEqual(self.cloud.puts, writes)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_ambiguous_worker_receipt_does_not_prove_source(self):
        self.partial()

        def malformed(role, q):
            result = self.env.rpc(role, q)
            if q["op"] == "send":
                result["parts"][0]["PartNumber"] = True
            return result

        with self.assertRaisesRegex(InputProblem, "source-prefix-mismatch"):
            self.park(rpc=malformed)
        self.assert_fenced()

    def test_bad_proof_never_supersedes_integrity_failure(self):
        self.partial()
        record = json.loads(self.raw)
        record["failure"] = dict(reason="part-changed", category="integrity")
        self.raw = json.dumps(record).encode()
        self.path.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        with self.assertRaisesRegex(InputProblem, "unresolved"):
            self.park()
        self.client.assert_not_called()
        self.assert_fenced()

    def test_alias_with_different_content_does_not_authorize_resume(self):
        self.partial()
        original = self.cloud.list_parts.side_effect

        def conflicting(**kw):
            page = original(**kw)
            if kw["UploadId"] == "alias-2":
                page["Parts"] = [dict(self.rows[1], ETag='"' + "f" * 32 + '"')]
            return page

        self.cloud.list_parts.side_effect = conflicting
        before = self.ledger()
        with self.assertRaisesRegex(InputProblem, "prefix-changed"):
            self.park()
        self.assert_fenced()
        self.assertEqual(self.ledger()["a"], before["a"] - 9)

    def test_retry_cannot_borrow_creation_time_across_a_closed_window(self):
        self.partial()
        record = json.loads(self.raw)
        record["history"].insert(-1, ["window-closed", record["history"][-1][1]])
        self.raw = json.dumps(record).encode()
        self.path.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        with self.assertRaisesRegex(InputProblem, "creation-history"):
            self.park()
        self.client.assert_not_called()
        self.assert_fenced()

    def test_missing_audited_part_is_a_conflict_before_reclaim(self):
        self.partial()
        self.park()
        before = self.ledger()["retained"]
        self.rows.clear()
        with self.assertRaisesRegex(InputProblem, "part-changed"):
            self.env.submit(self.env.first)
        self.assertEqual(self.ledger()["retained"], before)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.cloud.puts, [(self.key, 1)])
