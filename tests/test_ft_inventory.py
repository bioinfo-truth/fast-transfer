"""Exercise inventory pagination, late state changes and independent order recovery."""

import fcntl
import os
import unittest
from unittest.mock import Mock, call, patch

import test_ft_expiry as expiry
from ft_public_worker import InputProblem
import ft_cleanup as gc


class Inventory(unittest.TestCase):
    def setUp(self):
        self.cloud = Mock()
        self.key = gc.PREFIX + "a" * 32 + "-0.bin"
        self.scope = dict(Bucket="fixture", Prefix=gc.PREFIX)
        self.cloud.list_objects_v2.return_value = dict(IsTruncated=False)
        self.cloud.list_multipart_uploads.return_value = dict(IsTruncated=False)

    def listing(self):
        return gc.listing(self.cloud, "fixture", gc.PREFIX)

    def test_object_and_upload_cursors_are_independent(self):
        a = dict(Key=self.key, ETag="a")
        b = dict(Key=self.key, UploadId="b")
        c = dict(Key=self.key, UploadId="c")
        self.cloud.list_objects_v2.side_effect = [
            dict(
                IsTruncated=True,
                NextContinuationToken="token+one",
                KeyCount=1,
                Contents=[dict(Key=self.key + ".bak")],
            ),
            dict(IsTruncated=False, KeyCount=1, Contents=[a]),
        ]
        self.cloud.list_multipart_uploads.side_effect = [
            dict(IsTruncated=True, NextKeyMarker=self.key, NextUploadIdMarker="b", Uploads=[b]),
            dict(IsTruncated=False, Uploads=[c]),
        ]
        self.assertEqual(self.listing(), {self.key: [a, b, c]})
        self.assertEqual(
            self.cloud.list_objects_v2.call_args_list,
            [
                call(**self.scope),
                call(**self.scope, ContinuationToken="token+one"),
            ],
        )
        self.assertEqual(
            self.cloud.list_multipart_uploads.call_args_list,
            [
                call(**self.scope),
                call(**self.scope, KeyMarker=self.key, UploadIdMarker="b"),
            ],
        )

    def test_repeating_continuation_token_stops_before_loop(self):
        self.cloud.list_objects_v2.return_value = dict(
            IsTruncated=True, NextContinuationToken="one"
        )
        with self.assertRaisesRegex(InputProblem, "inventory-truncated"):
            self.listing()
        self.assertEqual(self.cloud.list_objects_v2.call_count, 2)
        self.cloud.list_multipart_uploads.assert_not_called()

    def test_missing_or_mismatched_markers_never_prove_absence(self):
        for page in (
            dict(IsTruncated=True, NextKeyMarker=self.key),
            dict(IsTruncated=True, NextKeyMarker="foreign", NextUploadIdMarker="upload"),
            dict(IsTruncated=False, NextKeyMarker=self.key, NextUploadIdMarker="upload"),
            dict(IsTruncated=False, Bucket="other"),
            dict(IsTruncated=False, Prefix="different/"),
            dict(IsTruncated=False, CommonPrefixes=[dict(Prefix=self.key)]),
            dict(IsTruncated=False, Uploads=[dict(Key=self.key)]),
        ):
            with self.subTest(page=page):
                self.cloud.list_multipart_uploads.return_value = page
                with self.assertRaisesRegex(InputProblem, "inventory"):
                    self.listing()

    def test_object_count_and_final_marker_must_agree(self):
        for fields in (
            dict(KeyCount=1),
            dict(KeyCount=False),
            dict(Name="other"),
            dict(NextContinuationToken="unfinished"),
            dict(Contents=[dict(Key=self.key, UploadId="wrong")]),
        ):
            with self.subTest(fields=fields):
                self.cloud.list_objects_v2.return_value = dict(IsTruncated=False, **fields)
                with self.assertRaisesRegex(InputProblem, "inventory"):
                    self.listing()

    def test_multiple_generations_across_pages_prevent_delete(self):
        self.cloud.list_objects_v2.return_value = dict(
            IsTruncated=False, Contents=[dict(Key=self.key)]
        )
        self.cloud.list_multipart_uploads.side_effect = [
            dict(IsTruncated=True, NextKeyMarker=self.key, NextUploadIdMarker="prior"),
            dict(IsTruncated=False, Uploads=[dict(Key=self.key, UploadId="current")]),
        ]
        with self.assertRaisesRegex(InputProblem, "multiple-generations"):
            gc.reconcile(self.cloud, "fixture", self.key, {}, 0, 1)
        self.cloud.delete_object.assert_not_called()
        self.cloud.abort_multipart_upload.assert_not_called()


class Timer(unittest.TestCase):
    def setUp(self):
        case = self.case = expiry.Expiry()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.env = case.env
        self.cloud = case.cloud
        self.stamp = self.env.root / "inventory.timestamp"

    def hourly(self):
        gc.sweep(self.env.root, lambda: (self.cloud, "test"), self.env.now)

    def test_damaged_journal_does_not_block_unrelated_expired_object(self):
        self.case.interrupt(parked=True)
        broken = self.env.root / ("d" * 32 + ".json")
        broken.write_bytes(b'{"partial":')
        os.utime(broken, (self.env.now - 4000,) * 2)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(broken.read_bytes(), b'{"partial":')
        self.assertFalse(self.cloud.objects or self.case.ledger()["retained"])
        self.assertEqual(self.case.state()["event"], "relay-expired")
        self.assertTrue(self.stamp.exists())
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_locked_damaged_journal_is_not_read(self):
        self.case.interrupt()
        self.case.path.write_text("{")
        os.utime(self.case.path, (self.env.now - 4000,) * 2)
        with (self.env.root / (self.case.job + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.assertTrue(self.cloud.objects)

    def test_daily_listing_failure_still_rechecks_known_keys_under_lock(self):
        self.case.interrupt(parked=True)
        before = self.case.ledger()

        def inventory(**kw):
            if kw["Prefix"] == gc.PREFIX:
                if "ContinuationToken" in kw:
                    raise TimeoutError("synthetic second page")
                return dict(IsTruncated=True, NextContinuationToken="second")
            return self.case.objects(**kw)

        self.cloud.list_objects_v2 = inventory
        with self.assertRaises(TimeoutError):
            self.case.sweep()
        after = self.case.ledger()
        self.assertEqual(after["a"], before["a"] - 6)
        self.assertEqual(after["b"], before["b"] - 1)
        self.assertEqual(after["projects"], before["projects"])
        self.assertFalse(self.cloud.objects or after["retained"])
        self.assertEqual(self.case.state()["event"], "relay-expired")
        self.assertFalse(self.stamp.exists())

    def test_unfinished_exact_lookup_preserves_object_and_charge(self):
        self.case.interrupt(parked=True)
        before = self.case.ledger()

        def incomplete(**kw):
            if kw["Prefix"] == gc.PREFIX:
                return self.case.objects(**kw)
            return dict(IsTruncated=False, KeyCount=1)

        self.cloud.list_objects_v2 = incomplete
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(self.case.ledger()["retained"], before["retained"])
        self.assertTrue(self.cloud.objects)
        self.assertIn("window", self.case.state())

    def test_stale_expired_window_without_cleanup_event_cannot_release_capacity(self):
        self.case.interrupt(parked=True)
        before = self.case.ledger()["retained"]
        row = self.case.state()
        row["expired_window"] = row.pop("window")
        gc.save(self.case.path, row)
        self.stamp.touch()
        os.utime(self.stamp, (self.env.now,) * 2)
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.hourly()
        self.assertEqual(self.case.ledger()["retained"], before)
        self.assertTrue(self.cloud.objects)

    def test_recheck_after_cleanup_crash_protects_a_new_generation(self):
        self.case.interrupt(parked=True)
        key = next(iter(self.cloud.objects))
        save = gc.save

        def stop(path, row):
            if path == self.env.ledger and not row["retained"]:
                raise SystemExit(72)
            save(path, row)

        self.stamp.touch()
        os.utime(self.stamp, (self.env.now,) * 2)
        with patch.object(gc, "save", side_effect=stop), self.assertRaises(SystemExit):
            self.hourly()
        charged = self.case.ledger()
        self.assertFalse(self.cloud.objects)
        self.assertEqual(self.case.state()["event"], "relay-expired")
        self.cloud.objects[key] = dict(ETag="another", ContentLength=10)
        self.hourly()
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(self.case.ledger()["retained"], charged["retained"])
        self.assertEqual(self.env.budget(self.env.first)["reason"], "cleanup-release-pending")
        del self.cloud.objects[key]
        self.hourly()
        self.assertFalse(self.case.ledger()["retained"])
        self.assertEqual(self.case.ledger()["a"], charged["a"] - 4)
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")

    def long_snapshot(self):
        self.env.snapshot.update(
            valid_until=self.env.now + 5 * gc.DAY, period_end=self.env.now + 10 * gc.DAY
        )

    def crash_before_release(self, *, abort=False):
        self.long_snapshot()
        self.env.register()
        save = expiry.shared.dyn.save
        event = "source-backoff" if abort else "window-closed"

        def stop(path, row):
            if (
                path == self.env.ledger
                and row.get("active") is None
                and self.case.path.exists()
                and self.case.state()["event"] == event
            ):
                raise SystemExit(72)
            save(path, row)

        def rpc(role, q):
            if abort and q["op"] == "send":
                raise InputProblem("short-source")
            return self.env.rpc(role, q)

        with (
            patch.object(expiry.shared.dyn, "save", side_effect=stop),
            patch.object(expiry.shared.cli, "rpc", side_effect=rpc),
            self.assertRaises(SystemExit),
        ):
            self.env.submit(self.env.first)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.assertNotIn("window", self.case.state())
        self.assertFalse(self.cloud.objects or self.cloud.uploads)
        os.utime(self.case.path, (self.env.now,) * 2)

    def test_inventory_debit_cannot_refresh_closed_order(self):
        self.crash_before_release()
        before = self.case.state()
        self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.case.age()
        os.utime(self.env.ledger, (self.env.now,) * 2)
        self.case.sweep()
        self.assertIsNone(self.case.ledger()["active"])
        self.assertEqual(self.case.state(), before)
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")
        writes = list(self.cloud.puts)
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.cloud.puts, writes)

    def test_hourly_rechecks_original_key_after_close(self):
        self.crash_before_release()
        self.case.age()
        self.stamp.touch()
        os.utime(self.stamp, (self.env.now,) * 2)
        key = self.cloud.created[0]
        self.cloud.objects[key] = dict(ETag="late", ContentLength=10)
        self.hourly()
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        del self.cloud.objects[key]
        self.hourly()
        self.assertIsNone(self.case.ledger()["active"])

    def test_invalid_close_cannot_release_active_slot(self):
        self.crash_before_release()
        row = self.case.state()
        row["pos"] += 1
        gc.save(self.case.path, row)
        self.case.age()
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)

    def test_timer_cannot_release_when_only_last_window_is_valid(self):
        self.crash_before_release()
        row = self.case.state()
        end = row["pos"]
        row["windows"] = [[1, end - 3, "b" * 64, 1], [end - 2, 2, "c" * 64, 1]]
        gc.save(self.case.path, row)
        self.case.age()
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)

    def test_empty_abort_crash_releases_after_retention_without_second_abort(self):
        self.crash_before_release(abort=True)
        self.case.age()
        self.case.sweep()
        self.assertIsNone(self.case.ledger()["active"])
        self.assertEqual(len(self.cloud.aborts), 1)
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_simulated_expiry_after_lost_sink_reply_uses_only_local_verified_bytes(self):
        self.long_snapshot()
        self.case.interrupt()
        self.env.now += 3 * gc.DAY
        self.cloud.objects.clear()
        writes = list(self.cloud.puts)
        with patch.object(self.cloud, "delete_object") as delete:
            self.case.sweep()
            delete.assert_not_called()
        self.assertEqual(self.case.state()["event"], "relay-expired")
        self.assertNotIn("record", self.case.state())
        self.assertIsNone(self.case.ledger()["active"])
        with patch.object(expiry.shared.worker, "endpoint") as storage:
            result = self.env.submit(self.env.first)
            storage.assert_not_called()
        self.assertEqual(result["state"], "complete")
        self.assertTrue(result["gzip_verified"])
        self.assertEqual(writes, self.cloud.puts)

    def test_simulated_expiry_of_parked_upload_releases_only_its_capacity(self):
        self.long_snapshot()
        self.case.park_upload()
        self.env.now += 3 * gc.DAY
        self.cloud.uploads.clear()
        before = self.case.ledger()
        self.case.sweep()
        after = self.case.ledger()
        self.assertEqual(after["projects"], before["projects"])
        self.assertEqual(after["a"], before["a"] - 4)
        self.assertEqual(after["peak"], after["gross_peak"])
        self.assertFalse(after["retained"] or self.cloud.aborts)
        self.assertEqual(self.case.state()["pos"], 0)
        self.assertNotIn("record", self.case.state())
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.cloud.created.count(self.case.key), 2)

    def test_budget_exhaustion_during_pagination_cannot_release_or_overdraw(self):
        self.case.interrupt(parked=True)
        ledger = self.case.ledger()
        ledger["a"] = 1
        gc.save(self.env.ledger, ledger)
        pages = Mock(return_value=dict(IsTruncated=True, NextContinuationToken="second"))
        self.cloud.list_objects_v2 = pages
        with self.assertRaisesRegex(InputProblem, "operations-exhausted"):
            self.case.sweep()
        self.assertEqual(pages.call_count, 1)
        self.assertEqual(self.case.ledger()["a"], 0)
        self.assertEqual(self.case.ledger()["retained"], ledger["retained"])
        self.assertTrue(self.cloud.objects)
        self.assertFalse(self.stamp.exists())

    def test_peer_progress_after_confirmed_close(self):
        self.crash_before_release()
        env = self.env
        before = self.case.ledger()
        raw = self.case.path.read_bytes()
        self.assertEqual(env.budget(env.second)["reason"], "reservation-busy")
        self.assertEqual(self.case.ledger(), before)
        job = expiry.shared.identity(env.second)
        with patch.object(expiry.shared.cli, "rpc") as rpc:
            for _ in range(2):
                allowed, blocked = expiry.shared.queue.candidates(
                    [job], lambda _: {}, claim=env.claim[env.second]
                )
                self.assertEqual((allowed, blocked), ([job], {}))
            rpc.assert_not_called()
        self.assertEqual(self.case.ledger(), dict(before, active=None))
        self.assertEqual(self.case.path.read_bytes(), raw)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        writes = list(self.cloud.puts)
        receipt = env.submit(env.first)
        self.assertEqual(receipt["sha256"], expiry.shared.digest(env.files[env.first]))
        self.assertEqual(receipt, env.submit(env.first))
        self.assertEqual(self.cloud.puts, writes)

    def test_changed_close_cannot_release_project_slot(self):
        self.crash_before_release()
        ledger = self.case.ledger()
        ledger["window_nonce"] = "0" * 32
        gc.save(self.env.ledger, ledger)
        self.assertEqual(self.env.budget(self.env.first)["reason"], "lost-checkpoint")
        self.case.age()
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)

    def test_conflicting_generation_prevents_finish_and_peer(self):
        self.crash_before_release()
        env = self.env
        key = self.cloud.created[0]
        self.cloud.objects[key] = dict(ETag="late", ContentLength=10)
        self.case.sweep()
        with self.assertRaisesRegex(PermissionError, "cleanup-release-pending"):
            env.submit(env.first)
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        del self.cloud.objects[key]
        self.hourly()
        self.assertIsNone(self.case.ledger()["active"])
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_changed_digest_cannot_release_even_with_valid_lengths(self):
        self.crash_before_release()
        row = self.case.state()
        row["windows"][0][2] = "0" * 64
        gc.save(self.case.path, row)
        self.case.age()
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.case.sweep()
        self.assertEqual(self.case.ledger()["active"], self.case.job)

    def test_old_window_cannot_release_live_next_upload(self):
        env = self.env
        env.files[env.first] = expiry.gzip.compress(
            b"x" * (27 * expiry.shared.dyn.Mi), compresslevel=0, mtime=0
        )
        env.configure()
        env.register()
        with self.assertRaises(SystemExit):
            expiry.shared.cli.transfer(
                env.first, None, "relay", cut=True, claim=env.claim[env.first]
            )
        closed = self.case.state()
        with (
            patch.object(expiry.shared.worker, "send", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            env.submit(env.first)
        held = self.case.ledger()
        self.assertTrue(self.cloud.uploads)
        gc.save(self.case.path, closed)
        self.case.age()
        with self.assertRaisesRegex(InputProblem, "review-required"):
            self.hourly()
        self.assertEqual(self.case.ledger()["active"], held["active"])
        self.assertTrue(self.cloud.uploads)

    def test_both_locks_and_fresh_authorization_required_for_close_repair(self):
        self.crash_before_release()
        env = self.env
        held = self.case.ledger()
        for name in ("window", self.case.job):
            with (env.root / (name + ".lock")).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(PermissionError, "reservation-busy"):
                    env.submit(env.second)
                self.assertEqual(self.case.ledger(), held)
        with self.assertRaisesRegex(PermissionError, "not-reserved"):
            expiry.shared.queue.transfer(expiry.shared.cli, env.second, claim=env.claim[env.first])
        env.now = env.snapshot["valid_until"]
        with self.assertRaisesRegex(PermissionError, "budget-expired"):
            env.submit(env.second)
        self.assertEqual(self.case.ledger(), held)
        expiry.shared.account.install(
            env.root, dict(env.snapshot, observed_at=env.now, valid_until=env.now + 9000)
        )
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_old_receipt_requires_new_inventory_of_previous_and_next_window(self):
        env = self.env
        env.files[env.first] = expiry.gzip.compress(
            b"x" * (27 * expiry.shared.dyn.Mi), compresslevel=0, mtime=0
        )
        env.configure()
        self.crash_before_release()
        row = self.case.state()
        row.pop("close_release")
        gc.save(self.case.path, row)
        self.assertEqual(env.budget(env.first)["reason"], "cleanup-release-pending")
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.case.age()
        self.stamp.touch()
        os.utime(self.stamp, (env.now,) * 2)
        key = gc.PREFIX + self.case.job + "-" + str(row["pos"]) + ".bin"
        self.cloud.uploads[key] = ({}, {})
        self.hourly()
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.assertIn(key, self.cloud.uploads)
        self.assertFalse(self.cloud.aborts)
        self.cloud.uploads.clear()
        self.hourly()
        self.assertIsNone(self.case.ledger()["active"])
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_process_dies_after_close_peer_runs_then_original_checks_receiver(self):
        env = self.env
        env.files[env.first] = expiry.gzip.compress(
            b"x" * (27 * expiry.shared.dyn.Mi), compresslevel=0, mtime=0
        )
        env.configure()
        env.register()
        persist = expiry.shared.dyn.save
        pid = os.fork()
        if not pid:

            def stop(path, row):
                if (
                    path == env.ledger
                    and not row["active"]
                    and self.case.state()["event"] == "window-closed"
                ):
                    os._exit(78)
                persist(path, row)

            try:
                with patch.object(expiry.shared.dyn, "save", side_effect=stop):
                    env.submit(env.first)
            finally:
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 78)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        state = self.case.state()
        self.assertGreater(state["pos"], 0)
        self.assertLess(state["pos"], len(env.files[env.first]))
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertNotIn("record", self.case.state())
        receipt = env.submit(env.first)
        self.assertEqual(receipt["sha256"], expiry.shared.digest(env.files[env.first]))
        self.assertEqual(receipt["md5"], state["publisher_md5"])
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(self.case.state()["windows"][0], state["windows"][0])
        self.assertEqual(
            [key for key in self.cloud.created if self.case.job in key],
            [gc.PREFIX + self.case.job + "-" + str(state["pos"]) + ".bin"],
        )

    def test_failed_followup_inventory_fences_local_repair(self):
        self.crash_before_release()
        env = self.env
        self.case.age()
        self.stamp.touch()
        os.utime(self.stamp, (env.now,) * 2)
        with (
            patch.object(self.cloud, "list_multipart_uploads", side_effect=TimeoutError),
            self.assertRaisesRegex(InputProblem, "review-required"),
        ):
            self.hourly()
        self.assertEqual(env.budget(env.first)["reason"], "cleanup-release-pending")
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.hourly()
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def interrupt_next_creation(self, *, stage):
        env = self.env
        env.files[env.first] = expiry.gzip.compress(
            b"x" * (27 * expiry.shared.dyn.Mi), compresslevel=0, mtime=0
        )
        env.configure()
        env.register()
        persist = expiry.shared.dyn.save

        def stop(path, row):
            persist(path, row)
            if path != env.ledger or not row["active"] or not self.case.state().get("pos"):
                return
            if (self.case.state()["event"] == "window-plan") == (stage == "reserve"):
                raise SystemExit(71)

        def lose_intent(path, row):
            persist(path, row)
            if row.get("event") == "create-intent" and row.get("pos"):
                raise SystemExit(71)

        module = expiry.shared.cli if stage == "intent" else expiry.shared.dyn
        crash = lose_intent if stage == "intent" else stop
        with patch.object(module, "save", side_effect=crash), self.assertRaises(SystemExit):
            env.submit(env.first)
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(self.case.ledger()["active"], self.case.job)
        self.assertNotIn("close_release", self.case.state())

    def test_peer_can_release_unissued_next_create(self):
        self.interrupt_next_creation(stage="reserve")
        env = self.env
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.case.corrupt()
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            env.submit(env.first)
        self.assertEqual(len(self.cloud.created), 2)
        self.assertIsNone(self.case.ledger()["active"])

    def test_local_intent_before_create_debit_can_resume(self):
        self.interrupt_next_creation(stage="intent")
        held = self.case.ledger()
        self.assertEqual(self.env.budget(self.env.first)["reason"], "create-release-pending")
        self.assertEqual(held, self.case.ledger())
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(len(self.cloud.created), 2)
        self.assertIsNone(self.case.ledger()["active"])

    def test_after_create_debit_uncertainty_still_blocks(self):
        self.interrupt_next_creation(stage="debit")
        env = self.env
        self.assertEqual(env.budget(env.first)["reason"], "reconcile-create")
        with self.assertRaisesRegex(PermissionError, "reconcile-create"):
            env.submit(env.first)
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(self.case.ledger()["active"], self.case.job)

    def test_precreate_recovery_survives_another_crash_and_account_refresh(self):
        self.interrupt_next_creation(stage="intent")
        env = self.env
        env.now += 1
        expiry.shared.account.install(
            env.root, dict(env.snapshot, observed_at=env.now, valid_until=env.now + 9000)
        )
        held = self.case.ledger()
        status = expiry.shared.cli.transfer(env.first, None, "status", claim=env.claim[env.first])
        self.assertEqual(status["reason"], "create-release-pending")
        self.assertEqual(held, self.case.ledger())
        persist = expiry.shared.dyn.save

        def crash(path, row):
            if path == env.ledger and row.get("active") is None:
                raise SystemExit(71)
            persist(path, row)

        with (
            patch.object(expiry.shared.dyn, "save", side_effect=crash),
            self.assertRaises(SystemExit),
        ):
            env.submit(env.second)
        self.assertEqual(self.case.state()["event"], "window-plan")
        self.assertEqual(self.case.ledger(), held)
        self.stamp.touch()
        os.utime(self.stamp, (env.now,) * 2)
        with patch.object(self.cloud, "list_objects_v2") as listing:
            self.hourly()
            listing.assert_not_called()
        released = dict(held, active=None)
        released.pop("precreate")
        self.assertEqual(self.case.ledger(), released)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_restored_plan_after_debit_cannot_reissue_create(self):
        self.interrupt_next_creation(stage="debit")
        env = self.env
        held = self.case.ledger()
        row = self.case.state()
        row.pop("window")
        row["history"].pop()
        row["event"] = row["history"][-1][0]
        self.assertEqual(row["event"], "window-plan")
        gc.save(self.case.path, row)
        with self.assertRaisesRegex(PermissionError, "lost-checkpoint"):
            env.submit(env.first)
        with self.assertRaisesRegex(PermissionError, "reservation-busy"):
            env.submit(env.second)
        self.assertEqual(self.case.ledger(), held)
        self.assertEqual(len(self.cloud.created), 1)
