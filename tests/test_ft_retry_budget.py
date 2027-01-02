"""Account and project headroom when the second of four real parts is interrupted."""

import gzip
import hashlib
import json
import unittest
from unittest.mock import patch

import test_ft_account as shared
from ft_public_worker import identity, InputProblem


class RetryBudget(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.files[env.first] = gzip.compress(b"a" * (17 * shared.dyn.Mi), compresslevel=0, mtime=0)
        env.configure()
        env.snapshot["projects"]["alpha"]["a"] = 13
        self.job = identity(env.first)
        self.path = env.root / (self.job + ".json")

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def state(self):
        return json.loads(self.path.read_bytes())

    def rollover(self):
        env = self.env
        env.now = env.snapshot["period_end"]
        shared.account.install(
            env.root,
            dict(
                env.snapshot,
                period_start=env.now,
                period_end=env.now + 200000,
                observed_at=env.now,
                valid_until=env.now + 10000,
            ),
        )

    def test_project_shortfall_parks_first_part_without_blocking_other_manifest(self):
        env = self.env
        env.register()
        env.interrupt = True
        with self.assertRaisesRegex(InputProblem, "project-exhausted"):
            env.submit(env.first)
        row = self.ledger()
        self.assertIsNone(row["active"])
        self.assertEqual(row["retained"][self.job]["bytes"], len(env.files[env.first]))
        self.assertEqual(self.state()["pos"], 0)
        self.assertEqual(self.state()["retry"]["reason"], "short-source")
        self.assertEqual(self.state()["event"], "source-backoff")
        status = shared.cli.transfer(env.first, None, "status", claim=env.claim[env.first])
        self.assertEqual(status["last_retry_blocker"], "project-exhausted")
        self.assertEqual(status["failure"], "source-truncated")
        self.assertEqual(status["verified_bytes"], 0)
        self.assertEqual(13 - row["projects"]["alpha"]["a"], 1000 - row["a"])
        self.assertEqual(row["projects"]["beta"]["a"], 800)
        self.assertEqual(len(env.cloud.puts), 1)
        key = env.cloud.created[0]
        self.assertIn(key, env.cloud.uploads)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        env.now += 301
        before = env.ledger.read_bytes()
        with patch.object(shared.cli, "rpc") as rpc:
            self.assertEqual(env.budget(env.first)["reason"], "project-exhausted")
            with self.assertRaisesRegex(PermissionError, "project-exhausted"):
                env.submit(env.first)
            rpc.assert_not_called()
        self.assertEqual(env.ledger.read_bytes(), before)
        self.rollover()
        env.interrupt = False
        receipt = env.submit(env.first)
        data = env.files[env.first]
        self.assertEqual(receipt["size"], len(data))
        self.assertNotIn("last_retry_blocker", receipt)
        self.assertEqual(receipt["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(receipt["md5"], hashlib.md5(data).hexdigest())
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(env.cloud.created.count(key), 1)
        self.assertEqual([i for name, i in env.cloud.puts if name == key], [1, 2, 3, 4])
        self.assertFalse(env.cloud.uploads or env.cloud.objects or self.ledger()["retained"])

    def test_empty_upload_keeps_credit_for_abort_confirmation(self):
        env = self.env
        env.register()
        with (
            patch.object(shared.worker, "send", side_effect=InputProblem("short-source")),
            self.assertRaisesRegex(InputProblem, "project-exhausted"),
        ):
            env.submit(env.first)
        self.assertEqual(env.cloud.aborts, env.cloud.created)
        self.assertEqual(len(env.cloud.aborts), 1)
        self.assertFalse(env.cloud.uploads or env.cloud.objects or env.cloud.puts)
        self.assertNotIn("window", self.state())
        row = self.ledger()
        self.assertIsNone(row["active"])
        self.assertFalse(row["retained"])
        self.assertEqual(row["projects"]["alpha"]["a"], 0)
        self.assertEqual(row["a"], 987)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_account_exhaustion_does_not_strand_the_shared_executor(self):
        env = self.env
        env.snapshot["limit"]["a"] = 1013
        env.snapshot["projects"]["alpha"]["a"] = 90
        env.register()
        env.interrupt = True
        with self.assertRaisesRegex(InputProblem, "operations-exhausted"):
            env.submit(env.first)
        row = self.ledger()
        self.assertIsNone(row["active"])
        self.assertIn(self.job, row["retained"])
        self.assertEqual(row["a"], 2)
        self.assertEqual(env.budget(env.second)["reason"], "operations-exhausted")
        self.assertFalse(env.cloud.aborts)
        self.assertEqual(len(env.cloud.puts), 1)

    def test_credit_for_puts_without_merge_does_not_authorize_another_send(self):
        env = self.env
        env.snapshot["projects"]["alpha"]["a"] = 14
        env.register()
        env.interrupt = True
        with (
            patch.object(shared.worker, "send", wraps=shared.worker.send) as sends,
            self.assertRaisesRegex(InputProblem, "project-exhausted"),
        ):
            env.submit(env.first)
        self.assertEqual(sends.call_count, 2)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["projects"]["alpha"]["a"], 3)
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_exact_remaining_credit_completes_all_missing_parts_and_merge(self):
        env = self.env
        env.snapshot["projects"]["alpha"]["a"] = 15
        env.register()
        send = shared.worker.send
        calls = []

        def recover(request, key):
            calls.append(key)
            env.interrupt = len(calls) < 3
            return send(request, key)

        with patch.object(shared.worker, "send", side_effect=recover):
            result = env.submit(env.first)
        self.assertEqual(result["state"], "complete")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 1)
        self.assertEqual(self.ledger()["projects"]["alpha"]["a"], 0)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual([i for _, i in env.cloud.puts], [1, 2, 3, 4])
        self.assertFalse(env.cloud.uploads or env.cloud.objects)

    def test_unconfirmed_abort_never_releases_or_retries(self):
        env = self.env
        env.register()
        with (
            patch.object(shared.worker, "send", side_effect=InputProblem("short-source")),
            patch.object(env.cloud, "abort_multipart_upload", side_effect=TimeoutError()) as abort,
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            env.submit(env.first)
        abort.assert_called_once()
        self.assertEqual(self.state()["event"], "abort-requested")
        self.assertEqual(self.ledger()["active"], self.job)
        env.now += 301
        self.assertEqual(env.budget(env.first)["reason"], "cleanup-unknown")
        self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")
        self.assertEqual(len(env.cloud.uploads), 1)

    def test_missing_upload_echo_on_last_list_never_authorizes_parking_or_abort(self):
        env = self.env
        env.register()
        original = env.cloud.list_parts
        queries = []

        def missing(**kw):
            page = original(**kw)
            queries.append(kw["UploadId"])
            if len(queries) == 3:
                page.pop("UploadId", None)
            else:
                page["UploadId"] = kw["UploadId"]
            return page

        with (
            patch.object(shared.worker, "send", side_effect=InputProblem("short-source")),
            patch.object(env.cloud, "list_parts", side_effect=missing),
            self.assertRaisesRegex(InputProblem, "inventory-unknown"),
        ):
            env.submit(env.first)
        self.assertEqual(len(queries), 3)
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertFalse(env.cloud.aborts or self.ledger()["retained"])
        self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")

    def test_reprobe_crossing_signing_deadline_releases_slot_before_new_capabilities(self):
        env = self.env
        env.snapshot["projects"]["alpha"]["a"] = 90
        env.register()
        env.interrupt = True
        original = env.rpc

        def slow(role, request):
            response = original(role, request)
            if request["op"] == "probe" and env.cloud.puts:
                env.now = env.snapshot["valid_until"] - 1800
            return response

        with (
            patch.object(shared.cli, "rpc", side_effect=slow),
            self.assertRaisesRegex(InputProblem, "reservation-ending"),
        ):
            env.submit(env.first)
        self.assertIsNone(self.ledger()["active"])
        self.assertIn(self.job, self.ledger()["retained"])
        self.assertEqual(len(env.cloud.puts), 1)
        self.assertEqual(env.budget(env.second)["reason"], "reservation-ending")
        self.assertEqual(env.budget(env.second)["recovery"], "wait-for-approved-budget")

    def test_lower_read_budget_after_backoff_exit_releases_without_worker_call(self):
        env = self.env
        env.snapshot["projects"]["alpha"]["a"] = 90
        env.register()
        env.interrupt = True

        def exit_during_wait(seconds):
            if self.state()["event"] == "source-backoff":
                raise SystemExit(72)

        with (
            patch.object(shared.time, "sleep", side_effect=exit_during_wait),
            self.assertRaises(SystemExit),
        ):
            env.submit(env.first)
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertNotIn("inflight", self.state()["window"])
        env.now += 301
        # One HEAD was spent already. After the next HEAD there are only
        # two reads left, fewer than the merge, GET and deletion checks.
        env.snapshot["projects"]["alpha"]["b"] = 4
        shared.account.install(env.root, dict(env.snapshot, observed_at=env.now))
        with patch.object(shared.cli, "rpc") as rpc:
            with self.assertRaisesRegex(InputProblem, "project-exhausted"):
                env.submit(env.first)
            rpc.assert_not_called()
        row = self.ledger()
        self.assertEqual(row["projects"]["alpha"]["b"], 2)
        self.assertIsNone(row["active"])
        self.assertEqual(row["retained"][self.job]["bytes"], len(env.files[env.first]))
        self.assertEqual(env.budget(env.first)["recovery"], "wait-for-approved-budget")
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.cloud.puts[0], (env.cloud.created[0], 1))
        self.assertFalse(env.cloud.aborts)

    def test_conflicting_abort_listing_does_not_release_a_scarce_slot(self):
        env = self.env
        env.register()
        with (
            patch.object(shared.worker, "send", side_effect=InputProblem("short-source")),
            patch.object(
                env.cloud,
                "list_multipart_uploads",
                return_value={
                    "IsTruncated": False,
                    "Uploads": [],
                    "Prefix": "unrelated/",
                },
            ),
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            env.submit(env.first)
        self.assertEqual(env.cloud.aborts, env.cloud.created)
        self.assertEqual(self.state()["event"], "abort-requested")
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertEqual(env.budget(env.first)["reason"], "cleanup-unknown")
        self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")

    def test_reclaim_write_crossing_deadline_reparks_without_issuing_puts(self):
        env = self.env
        env.snapshot["projects"]["alpha"]["a"] = 90
        env.register()
        env.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            env.submit(env.first)
        parked = self.ledger()
        env.interrupt = False
        env.now += 301
        original = shared.dyn.save

        def advance_on_reclaim(path, row):
            original(path, row)
            if path == env.ledger and row["active"] == self.job:
                env.now = env.snapshot["valid_until"] - 1800

        with (
            patch.object(shared.dyn, "save", side_effect=advance_on_reclaim),
            patch.object(shared.worker, "send") as send,
            self.assertRaisesRegex(InputProblem, "reservation-ending"),
        ):
            env.submit(env.first)
        send.assert_not_called()
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.ledger()["retained"], parked["retained"])
        self.assertEqual(self.ledger()["peak"], parked["peak"])
        self.assertEqual(len(env.cloud.puts), 1)
