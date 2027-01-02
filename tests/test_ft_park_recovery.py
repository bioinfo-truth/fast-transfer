"""Kill the controller between durable backoff and transferring the slot to retained."""

import fcntl
import json
import os
import unittest
from unittest.mock import Mock, patch

import test_ft_account as shared
from ft_public_worker import InputProblem, identity, save


class ParkRecovery(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.register()
        self.job = identity(env.first)
        self.other = identity(env.second)
        self.path = env.root / (self.job + ".json")
        self.stamp = env.root / "inventory.timestamp"
        self.stamp.touch()
        os.utime(self.stamp, (env.now,) * 2)

    def state(self):
        return json.loads(self.path.read_bytes())

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def interrupt(self, receiver=False, *, after=False):
        env = self.env
        persist = shared.dyn.save

        def fail(path, row):
            if path == env.ledger and not row["active"] and self.job in row["retained"]:
                if after:
                    persist(path, row)
                raise SystemExit(72)
            persist(path, row)

        def rpc(role, q):
            if receiver and q["op"] == "sink":
                raise InputProblem("receiver-space")
            return env.rpc(role, q)

        env.interrupt = not receiver
        with (
            patch.object(shared.dyn, "save", side_effect=fail),
            patch.object(shared.cli, "rpc", side_effect=rpc),
            self.assertRaises(SystemExit),
        ):
            env.submit(env.first)
        env.interrupt = False
        self.assertEqual(
            self.state()["event"], "receiver-backoff" if receiver else "source-backoff"
        )
        self.assertEqual(self.ledger()["active"], None if after else self.job)
        self.assertEqual(self.job in self.ledger()["retained"], after)
        return self.ledger()

    def timer(self):
        connect = Mock(side_effect=AssertionError("storage was contacted"))
        shared.cleanup.sweep(self.env.root, connect, self.env.now)
        connect.assert_not_called()

    def check_parked(self, before):
        data = self.ledger()
        self.assertIsNone(data["active"])
        held = data["retained"][self.job]
        self.assertEqual(held["bytes"], len(self.env.files[self.env.first]))
        self.assertEqual(held["nonce"], self.state()["window"]["nonce"])
        self.assertEqual(data["peak"] + held["bytes"], before["peak"])
        for k in ("a", "b", "projects"):
            self.assertEqual(data[k], before[k])
        self.assertFalse(self.env.cloud.aborts)

    def test_source_crash_next_project_runs_immediately_then_original_resumes(self):
        before = self.interrupt()
        env = self.env
        key = env.cloud.created[0]
        with patch.object(shared.cli, "rpc") as rpc:
            self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")
            self.assertEqual(self.ledger(), before)
            allowed, blocked = shared.queue.candidates(
                [self.other], lambda job: {}, claim=env.claim[env.second]
            )
            self.assertEqual((allowed, blocked), ([self.other], {}))
            rpc.assert_not_called()
        self.check_parked(before)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual([i for k, i in env.cloud.puts if k == key], [1])
        env.now += 301
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.assertEqual([i for k, i in env.cloud.puts if k == key], [1, 2])
        self.assertEqual(env.cloud.created.count(key), 1)
        self.assertFalse(self.ledger()["retained"])

    def test_receiver_crash_timer_charges_object_once_without_resetting_clock(self):
        before = self.interrupt(receiver=True)
        stamp = self.path.stat().st_mtime_ns
        self.timer()
        self.check_parked(before)
        parked = self.ledger()
        self.assertEqual(parked["retained"][self.job]["etag"], "version")
        self.timer()
        self.assertEqual(self.ledger(), parked)
        self.assertEqual(self.path.stat().st_mtime_ns, stamp)
        self.assertTrue(self.env.cloud.objects)
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")
        writes = list(self.env.cloud.puts)
        self.env.now += 301
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.env.cloud.puts, writes)

    def test_crash_after_ledger_save_does_not_charge_twice(self):
        before = self.interrupt(after=True)
        self.timer()
        self.assertEqual(before, self.ledger())
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_locked_owner_and_unapproved_contender_cannot_trigger_repair(self):
        before = self.interrupt()
        env = self.env
        with self.assertRaisesRegex(PermissionError, "not-reserved"):
            shared.queue.transfer(shared.cli, env.second, claim=env.claim[env.first])
        with (env.root / (self.job + ".lock")).open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.timer()
            with self.assertRaisesRegex(PermissionError, "reservation-busy"):
                env.submit(env.second)
        self.assertEqual(before, self.ledger())
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_wrong_owner_corrupt_parts_or_unknown_put_never_unpins(self):
        before = self.interrupt()
        original = self.path.read_bytes()
        for change in ("approval", "seen", "inflight", "nonce"):
            row = json.loads(original)
            if change == "approval":
                row["approval"] = list(self.env.claim[self.env.second])
            else:
                row["window"][change] = {"seen": {}, "inflight": [2], "nonce": "0" * 32}[change]
            save(self.path, row)
            with self.subTest(change=change):
                with self.assertRaisesRegex(InputProblem, "review-required"):
                    self.timer()
                with self.assertRaisesRegex(PermissionError, "reservation-busy"):
                    self.env.submit(self.env.second)
                self.assertEqual(before, self.ledger())

    def test_process_exits_with_locks_held_and_restart_repairs_local_ledger(self):
        env = self.env
        persist = shared.dyn.save
        pid = os.fork()
        if not pid:

            def exit_before_rename(path, row):
                if path == env.ledger and self.job in row["retained"]:
                    os._exit(73)
                persist(path, row)

            try:
                env.interrupt = True
                with patch.object(shared.dyn, "save", side_effect=exit_before_rename):
                    env.submit(env.first)
            finally:
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        before = self.ledger()
        self.assertEqual(before["active"], self.job)
        self.assertEqual(self.state()["window"]["park_intent"]["bytes"], len(env.files[env.first]))
        raw = env.ledger.read_bytes()
        self.assertEqual(env.budget(env.first)["reason"], "park-release-pending")
        self.assertEqual(env.ledger.read_bytes(), raw)
        self.timer()
        self.check_parked(before)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_expired_snapshot_preserves_slot_until_refresh(self):
        before = self.interrupt()
        env = self.env
        env.now = env.snapshot["valid_until"]
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.timer()
        with self.assertRaisesRegex(PermissionError, "budget-expired"):
            env.submit(env.second)
        self.assertEqual(self.ledger(), before)
        shared.account.install(
            env.root, dict(env.snapshot, observed_at=env.now, valid_until=env.now + 9000)
        )
        self.timer()
        self.check_parked(before)

    def test_another_window_nonce_or_replayed_journal_cannot_release_slot(self):
        before = self.interrupt(receiver=True)
        wrong = dict(before, window_nonce="0" * 32)
        save(self.env.ledger, wrong)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.timer()
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            self.env.submit(self.env.second)
        self.assertEqual(self.ledger(), wrong)
        self.assertTrue(self.env.cloud.objects)

    def test_unknown_put_never_gains_intent_by_timing_out(self):
        env = self.env
        with (
            patch.object(shared.worker, "send", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            env.submit(env.first)
        before = self.ledger()
        self.assertNotIn("park_intent", self.state()["window"])
        env.now += 301
        self.timer()
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.assertEqual(self.ledger(), before)

    def test_lost_receiver_and_finish_replies_after_reclaim(self):
        env = self.env
        self.interrupt(receiver=True)
        self.timer()
        env.now += 301
        for op in ("sink", "finish"):

            def lose(role, q):
                result = env.rpc(role, q)
                if q["op"] == op:
                    raise TimeoutError()
                return result

            with patch.object(shared.cli, "rpc", side_effect=lose), self.assertRaises(TimeoutError):
                env.submit(env.first)
            self.assertNotIn("park_intent", self.state().get("window", {}))
        self.assertEqual(self.state()["event"], "window-closed")
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.assertEqual(len(env.cloud.created), 1)
        self.assertFalse(env.cloud.objects or self.ledger()["retained"])

    def test_incomplete_or_invalid_neighbor_journal_does_not_discard_ready_jobs(self):
        env = self.env
        bad = ["0" * 32, "1" * 32, "2" * 32, "3" * 32, "4" * 32]
        claim = env.claim[env.second]

        def load(job):
            if job == bad[0]:
                return json.loads('{"partial":')
            if job == bad[1]:
                return []
            if job == bad[2]:
                return dict(approval=list(claim), failure="broken")
            if job == bad[3]:
                return dict(approval=list(claim), event=[])
            if job == bad[4]:
                raise PermissionError("private details")
            return {}

        before = self.ledger()
        allowed, blocked = shared.queue.candidates([*bad, self.other], load, claim=claim)
        self.assertEqual(allowed, [self.other])
        self.assertEqual(blocked, dict.fromkeys(bad, "review"))
        self.assertEqual(before, self.ledger())

    def test_retrying_an_already_parked_probe_does_not_break_crash_recovery(self):
        self.interrupt(after=True)
        env = self.env
        env.now += 301

        def fail_probe(role, q):
            if q["op"] == "probe":
                raise InputProblem("source-connection")
            return env.rpc(role, q)

        with (
            patch.object(shared.cli, "rpc", side_effect=fail_probe),
            self.assertRaisesRegex(InputProblem, "source-connection"),
        ):
            env.submit(env.first)
        env.now += 301
        persist = shared.dyn.save

        def reclaim(path, row):
            persist(path, row)
            if path == env.ledger and row["active"] == self.job:
                raise SystemExit(77)

        with patch.object(shared.dyn, "save", side_effect=reclaim), self.assertRaises(SystemExit):
            env.submit(env.first)
        held = self.ledger()
        self.assertEqual(held["active"], self.job)
        self.timer()
        self.check_parked(held)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def aged_objects(self):
        from datetime import datetime, timezone

        env = self.env
        written = datetime.fromtimestamp(env.now, timezone.utc)

        def inventory(Bucket, Prefix):
            return dict(
                IsTruncated=False,
                Contents=[
                    dict(Key=k, ETag=v["ETag"], Size=v["ContentLength"], LastModified=written)
                    for k, v in env.cloud.objects.items()
                    if k.startswith(Prefix)
                ],
            )

        env.cloud.list_objects_v2 = inventory
        os.utime(self.path, (env.now,) * 2)
        self.enterContext(patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="1"))

    def test_timer_repairs_and_cleans_due_object_at_original_deadline(self):
        before = self.interrupt(receiver=True)
        env = self.env
        self.aged_objects()
        env.now += 3601
        with patch.object(env.cloud, "delete_object", wraps=env.cloud.delete_object) as delete:
            shared.cleanup.sweep(env.root, lambda: (env.cloud, "test"), env.now)
            self.timer()
            delete.assert_called_once_with(
                Bucket="test", Key=env.cloud.created[0], IfMatch="version"
            )
        row = self.ledger()
        self.assertEqual(self.state()["event"], "relay-expired")
        self.assertNotIn("record", self.state())
        self.assertFalse(env.cloud.objects or row["retained"] or row["active"])
        self.assertEqual(row["peak"], before["peak"])
        self.assertEqual(row["projects"], before["projects"])
        self.assertEqual(row["a"], before["a"] - 4)
        self.assertEqual(row["b"], before["b"] - 1)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_mismatched_active_generation_blocks_reentry_and_expiry(self):
        env = self.env

        def stop(role, q):
            if q["op"] == "sink":
                raise TimeoutError()
            return env.rpc(role, q)

        with patch.object(shared.cli, "rpc", side_effect=stop), self.assertRaises(TimeoutError):
            env.submit(env.first)
        self.aged_objects()
        env.now += 3601
        row = dict(self.ledger(), window_nonce="0" * 32)
        save(env.ledger, row)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.timer()
        self.assertEqual(env.budget(env.first)["reason"], "binding")
        with self.assertRaisesRegex(PermissionError, "binding"):
            env.submit(env.first)
        self.assertEqual(self.ledger(), row)
        self.assertTrue(env.cloud.objects)
