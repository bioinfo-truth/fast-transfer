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
