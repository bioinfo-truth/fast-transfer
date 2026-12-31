"""Interrupt an empty MPU abort across the order journal, budget and queue."""

from datetime import datetime, timezone
import fcntl
import gzip
import json
import os
import unittest
from unittest.mock import patch

import test_ft_account as shared
from ft_public_worker import InputProblem, identity, save


class AbortRecovery(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.register()
        self.enterContext(patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="1"))
        self.job = identity(env.first)
        self.peer = identity(env.second)
        self.path = env.root / (self.job + ".json")
        self.created = datetime.fromtimestamp(env.now, timezone.utc)
        self.cloud = env.cloud
        self.cloud.list_objects_v2 = lambda **kw: dict(IsTruncated=False, Contents=[])

    def state(self):
        return json.loads(self.path.read_bytes())

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def lose_abort(self, *, applied, reason="source-access-denied"):
        env = self.env
        abort = self.cloud.abort_multipart_upload

        def lose(**kw):
            if applied:
                abort(**kw)
            raise TimeoutError()

        with (
            patch.object(shared.worker, "send", side_effect=InputProblem(reason)),
            patch.object(self.cloud, "abort_multipart_upload", side_effect=lose) as calls,
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            env.submit(env.first)
        calls.assert_called_once()
        self.assertEqual(self.state()["event"], "abort-requested")
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertFalse(self.cloud.puts)

    def recheck(self):
        env = self.env
        return shared.cli.transfer(env.first, None, "relay", claim=env.claim[env.first])

    def test_denial_must_not_mask_uncertain_abort(self):
        self.lose_abort(applied=True)
        env = self.env
        for result in (
            env.budget(env.first),
            shared.cli.transfer(env.first, None, "status", claim=env.claim[env.first]),
        ):
            self.assertEqual(result["reason"], "cleanup-unknown")
            self.assertEqual(result["recovery"], "reconcile-object-and-upload")
        with self.assertRaisesRegex(PermissionError, "cleanup-unknown"):
            env.submit(env.first)

    def test_denial_allows_only_absence_recheck_then_peer(self):
        self.lose_abort(applied=True)
        before = self.ledger()
        env = self.env
        with (
            patch.object(shared.cli, "rpc") as rpc,
            patch.object(self.cloud, "abort_multipart_upload") as abort,
            patch.object(self.cloud, "create_multipart_upload") as create,
            self.assertRaisesRegex(InputProblem, "source-access-denied"),
        ):
            self.recheck()
        abort.assert_not_called()
        create.assert_not_called()
        rpc.assert_not_called()
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.state()["event"], "source-blocked")
        self.assertEqual(self.state()["failure"]["reason"], "source-access-denied")
        self.assertNotIn("record", self.state())
        for unit in ("a", "b"):
            self.assertEqual(self.ledger()[unit], before[unit] - 1)
        with self.assertRaisesRegex(PermissionError, "source-access-denied"):
            env.submit(env.first)
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def test_timer_does_not_repeat_unknown_abort_even_after_retention(self):
        self.lose_abort(applied=False, reason="short-source")
        env = self.env
        os.utime(self.path, (env.now, env.now))
        env.now += 3601
        listing = self.cloud.list_multipart_uploads

        def uploads(**kw):
            page = listing(**kw)
            for row in page["Uploads"]:
                row.update(Initiated=self.created, StorageClass="STANDARD")
            return page

        with (
            patch.object(self.cloud, "list_multipart_uploads", side_effect=uploads),
            patch.object(
                self.cloud, "abort_multipart_upload", wraps=self.cloud.abort_multipart_upload
            ) as abort,
        ):
            shared.cleanup.sweep(env.root, lambda: (self.cloud, "test"), env.now)
            abort.assert_not_called()
            self.assertEqual(self.ledger()["active"], self.job)
            self.assertEqual(self.state()["event"], "abort-requested")
            self.cloud.uploads.clear()
            shared.cleanup.sweep(env.root, lambda: (self.cloud, "test"), env.now)
            abort.assert_not_called()
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(self.state()["event"], "relay-expired")
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def crash_before_release(self, reason="short-source"):
        env = self.env
        original = shared.dyn.save

        def crash(path, record):
            if path == env.ledger and record.get("active") is None and self.cloud.aborts:
                raise SystemExit(77)
            original(path, record)

        with (
            patch.object(shared.worker, "send", side_effect=InputProblem(reason)),
            patch.object(shared.dyn, "save", side_effect=crash),
            self.assertRaises(SystemExit),
        ):
            env.submit(env.first)
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertNotIn("window", self.state())
        self.assertEqual(len(self.cloud.aborts), 1)
        self.assertFalse(self.cloud.objects or self.cloud.uploads)
        return self.ledger()

    def candidates(self):
        return shared.queue.candidates(
            [self.peer], lambda _: {}, claim=self.env.claim[self.env.second]
        )

    def test_peer_releases_only_a_confirmed_abort_during_cooldown(self):
        held = self.crash_before_release()
        env = self.env
        with patch.object(shared.cli, "rpc") as rpc:
            self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")
            self.assertEqual(self.ledger(), held)
            self.assertEqual(self.candidates(), ([self.peer], {}))
            self.assertEqual(self.ledger(), dict(held, active=None))
            self.assertEqual(env.budget(env.first)["reason"], "retry-pending")
            rpc.assert_not_called()
        self.assertEqual(env.submit(env.second)["state"], "complete")
        env.now += 301
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.assertEqual(len(self.cloud.aborts), 1)
        self.assertFalse(self.cloud.uploads or self.cloud.objects)

    def test_damaged_intent_cannot_check_an_unrelated_empty_key(self):
        self.lose_abort(applied=False)
        before = self.ledger()
        state = self.state()
        state["pos"] = 1
        save(self.path, state)
        with (
            patch.object(self.cloud, "list_multipart_uploads") as listing,
            patch.object(shared.cli, "rpc") as rpc,
            self.assertRaisesRegex(InputProblem, "abort-binding"),
        ):
            self.recheck()
        rpc.assert_not_called()
        listing.assert_not_called()
        self.assertEqual(self.ledger(), before)
        os.utime(self.path, (self.env.now,) * 2)
        self.env.now += 3601
        with self.assertRaisesRegex(InputProblem, "review-required"):
            shared.cleanup.sweep(self.env.root, lambda: (self.cloud, "test"), self.env.now)
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertFalse(self.cloud.aborts)

    def test_still_listed_or_late_object_keeps_denied_source_fenced(self):
        self.lose_abort(applied=False)
        env = self.env
        key = self.cloud.created[0]
        with patch.object(shared.cli, "rpc") as rpc:
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.recheck()
            self.cloud.uploads.clear()
            self.cloud.objects[key] = dict(ETag="late")
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.recheck()
            rpc.assert_not_called()
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(self.state()["event"], "abort-requested")
        self.assertFalse(self.cloud.aborts)
        self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")

    def test_locked_owner_changed_receipt_or_stale_snapshot_cannot_release(self):
        env = self.env
        held = self.crash_before_release()
        self.assertEqual(env.budget(env.first)["reason"], "abort-release-pending")
        blocked = ([], {self.peer: "reservation-busy"})
        with (env.root / (self.job + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.candidates(), blocked)
        with self.assertRaisesRegex(PermissionError, "not-reserved"):
            shared.queue.transfer(shared.cli, env.second, claim=env.claim[env.first])
        raw = self.path.read_bytes()
        for change in ("session", "upload", "offset", "approval", "event", "proof"):
            state = json.loads(raw)
            receipt = state["abort_release"]
            if change == "session":
                receipt["nonce"] = "0" * 32
            elif change == "offset":
                state["pos"] += 1
            elif change == "approval":
                state["approval"] = list(env.claim[env.second])
            elif change == "event":
                state["history"][-2][0] = "parts-requested"
            else:
                receipt[change] = "changed"
            save(self.path, state)
            with self.subTest(change=change):
                self.assertEqual(self.candidates(), blocked)
                self.assertEqual(self.ledger(), held)
        save(self.path, json.loads(raw))
        env.now += 9001
        with self.assertRaisesRegex(PermissionError, "budget-expired"):
            env.submit(env.second)
        self.assertEqual(self.ledger(), held)
        shared.account.install(
            env.root, dict(env.snapshot, observed_at=env.now, valid_until=env.now + 9000)
        )
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(len(self.cloud.aborts), 1)

    def test_denied_source_preserves_failure_after_peer_repairs_slot(self):
        env = self.env
        held = self.crash_before_release("source-access-denied")
        self.assertEqual(self.candidates(), ([self.peer], {}))
        self.assertEqual(self.ledger(), dict(held, active=None))
        self.assertEqual(self.candidates(), ([self.peer], {}))
        self.assertEqual(self.ledger(), dict(held, active=None))
        self.assertEqual(env.budget(env.first)["reason"], "source-access-denied")
        with self.assertRaisesRegex(PermissionError, "source-access-denied"):
            env.submit(env.first)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertNotIn("record", self.state())
        self.assertEqual(len(self.cloud.aborts), 1)

    def test_process_dies_after_absence_before_ledger_commit(self):
        env = self.env
        persist = shared.dyn.save
        pid = os.fork()
        if not pid:

            def interrupt(path, record):
                if path == env.ledger and record.get("active") is None and self.cloud.aborts:
                    os._exit(77)
                persist(path, record)

            try:
                with (
                    patch.object(shared.worker, "send", side_effect=InputProblem("short-source")),
                    patch.object(shared.dyn, "save", side_effect=interrupt),
                ):
                    env.submit(env.first)
            finally:
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 77)
        self.assertEqual(self.state()["abort_release"]["nonce"], self.ledger()["window_nonce"])
        self.assertEqual(self.ledger()["active"], self.job)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        env.now += 301
        self.assertEqual(env.submit(env.first)["sha256"], shared.digest(env.files[env.first]))
        self.assertNotIn("abort_release", self.state())
        self.assertIsNone(self.ledger()["active"])
        self.assertFalse(self.cloud.aborts or self.cloud.objects or self.cloud.uploads)

    def test_late_inventory_supersedes_saved_absence_until_new_complete_inventory(self):
        self.crash_before_release()
        env = self.env
        key = self.cloud.created[0]
        with (
            patch.object(
                self.cloud,
                "list_objects_v2",
                return_value=dict(IsTruncated=False, Contents=[dict(Key=key)]),
            ),
            patch.object(self.cloud, "delete_object") as delete,
        ):
            shared.cleanup.sweep(env.root, lambda: (self.cloud, "test"), env.now, daily=True)
            delete.assert_not_called()
            self.assertEqual(self.ledger()["active"], self.job)
            self.assertEqual(env.budget(env.first)["reason"], "cleanup-release-pending")
            self.assertEqual(self.candidates(), ([], {self.peer: "reservation-busy"}))
        shared.cleanup.sweep(env.root, lambda: (self.cloud, "test"), env.now)
        self.assertIsNone(self.ledger()["active"])
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(len(self.cloud.aborts), 1)


class NextWindowAbort(unittest.TestCase):
    def test_recheck_requires_previous_window_bytes_before_another_upload(self):
        env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.files[env.first] = gzip.compress(b"x" * (17 * shared.dyn.Mi), compresslevel=0, mtime=0)
        env.configure()
        env.register()
        self.enterContext(patch.dict(os.environ, FT_RELAY_WINDOW_MIB="16"))
        send = shared.worker.send
        abort = env.cloud.abort_multipart_upload

        def stop_second(request, key):
            if request["pos"]:
                raise InputProblem("short-source")
            return send(request, key)

        def lose(**kw):
            abort(**kw)
            raise TimeoutError()

        with (
            patch.object(shared.worker, "send", side_effect=stop_second),
            patch.object(env.cloud, "abort_multipart_upload", side_effect=lose),
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            env.submit(env.first)
        self.assertEqual(len(env.cloud.created), 2)
        part = next((env.root / "incoming").glob("*/data.part"))
        with part.open("r+b") as stream:
            stream.write(b"X")
        env.now += 301
        with (
            patch.object(
                env.cloud, "create_multipart_upload", wraps=env.cloud.create_multipart_upload
            ) as create,
            self.assertRaisesRegex(InputProblem, "transport-hash"),
        ):
            shared.cli.transfer(env.first, None, "relay", claim=env.claim[env.first])
        create.assert_not_called()
        self.assertEqual(len(env.cloud.aborts), 1)
        self.assertEqual(env.submit(env.second)["state"], "complete")
