import unittest
import os
import tempfile
import json
import time
import fcntl
from unittest.mock import Mock, patch
from pathlib import Path
from datetime import datetime, timezone
from scripts import ft_cleanup as gc
import ft_dynamic as dyn


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.s = Mock()
        self.url = "https://example.invalid/demo.bin"
        self.n = gc.identity(self.url)
        self.key = gc.PREFIX + self.n + "-0.bin"
        self.row = dict(Key=self.key, Size=5, ETag="tag", LastModified=datetime.now(timezone.utc))
        self.win = dict(nonce="a" * 32, upload="u", length=5)
        self.path = self.base / (self.n + ".json")
        self.now = time.time() + 90000
        self.s.list_objects_v2.return_value = {"IsTruncated": False, "Contents": [self.row]}
        self.s.list_multipart_uploads.return_value = {"IsTruncated": False}
        self.s.head_object.return_value = dict(
            Metadata={"session": "a" * 32}, ETag="tag", ContentLength=5,
            LastModified=self.row["LastModified"],
        )
        gc.save(
            self.path,
            dict(
                n=self.n,
                url=self.url,
                history=[["started", time.time()]],
                pos=0,
                window=self.win,
                route="r2",
            ),
        )

    def clean(self):
        gc.clean(self.base, self.n, set(), self.now, lambda: (self.s, "b"))

    def test_incomplete_listing_never_releases_a_reservation(self):
        ledger = self.base / "allowance.json"
        gc.save(ledger, dict(jobs=[self.n], active=self.n))
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        for response in ({}, {"IsTruncated": True}, {"IsTruncated": None}):
            with self.subTest(response=response):
                self.s.list_multipart_uploads.return_value = response
                with self.assertRaisesRegex(ValueError, "inventory"):
                    self.clean()
                self.assertIn("window", json.loads(self.path.read_bytes()))
                self.assertEqual(json.loads(ledger.read_bytes())["active"], self.n)
        self.s.abort_multipart_upload.assert_not_called()

    def test_uncertain_parts_listing_cannot_authorize_an_abort(self):
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        row = dict(Key=self.key, Initiated=self.row["LastModified"], UploadId="listed")
        self.s.list_multipart_uploads.return_value = {"IsTruncated": False, "Uploads": [row]}
        for reply in ({"Key": self.key}, {"Key": self.key, "IsTruncated": True}):
            self.s.list_parts.return_value = reply
            self.clean()
            self.s.abort_multipart_upload.assert_not_called()
            self.assertIn("window", json.loads(self.path.read_bytes()))

    def test_configured_pause_checks_local_and_remote_age(self):
        with patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="48"):
            self.clean()
            self.s.list_objects_v2.assert_not_called()
            self.now += gc.DAY
            self.row["LastModified"] = datetime.fromtimestamp(self.now - gc.DAY, timezone.utc)
            self.clean()
            self.s.delete_object.assert_not_called()
            self.s.head_object.return_value["LastModified"] = self.row["LastModified"]
            self.now += gc.DAY + 1
            self.s.list_objects_v2.side_effect = [
                {"IsTruncated": False, "Contents": [self.row]},
                {"IsTruncated": False},
            ]
            self.clean()
            self.s.delete_object.assert_called_once()

    def test_shorter_pause_reaches_sweep_before_daily_inventory(self):
        (self.base / "inventory.timestamp").touch()
        t = 1798682919
        gc.save(
            self.base / "allowance.json",
            dict(
                start=t,
                end=t + 10800,
                tier="STANDARD",
                jobs=[self.n],
                active=self.n,
                a=10,
                b=5,
                peak=100,
            ),
        )
        os.utime(self.base / "inventory.timestamp", (t, t))
        self.row["LastModified"] = datetime.fromtimestamp(t, timezone.utc)
        self.s.head_object.return_value["LastModified"] = self.row["LastModified"]
        state = json.loads(self.path.read_bytes())
        state["history"][-1][1] = t
        gc.save(self.path, state)
        os.utime(self.path, (t, t))
        self.s.list_objects_v2.side_effect = [
            {"IsTruncated": False, "Contents": [self.row]},
            {"IsTruncated": False},
        ]
        with (
            patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="2"),
            patch.object(time, "time", return_value=t + 7202),
        ):
            gc.sweep(self.base, lambda: (self.s, "b"), t + 7202)
        self.s.delete_object.assert_called_once()
        self.assertEqual(json.loads(self.path.read_bytes())["event"], "relay-expired")

    def test_invalid_pause_config_never_touches_storage(self):
        connect = Mock()
        for hours in ("", "0", "-1", "1.5", "abc"):
            with patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS=hours):
                with self.assertRaisesRegex(ValueError, "invalid-pause-retention"):
                    gc.sweep(self.base, connect, self.now, daily=True)
        connect.assert_not_called()

    def test_recent_identical_rewrite_after_listing_keeps_slot_and_checkpoint(self):
        ledger = self.base / "allowance.json"
        gc.save(ledger, dict(jobs=[self.n], active=self.n))
        original = self.path.read_bytes()
        fresh = datetime.fromtimestamp(self.now - 1, timezone.utc)
        self.s.head_object.return_value["LastModified"] = fresh
        self.s.list_objects_v2.side_effect = [
            {"IsTruncated": False, "Contents": [self.row]}, {"IsTruncated": False}
        ]
        self.clean()
        self.s.delete_object.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(json.loads(ledger.read_bytes())["active"], self.n)
        self.row["LastModified"] = fresh
        self.now += gc.DAY
        self.s.list_objects_v2.side_effect = [
            {"IsTruncated": False, "Contents": [self.row]}, {"IsTruncated": False}
        ]
        self.clean()
        self.s.delete_object.assert_called_once_with(Bucket="b", Key=self.key, IfMatch="tag")
        self.assertIsNone(json.loads(ledger.read_bytes())["active"])
        self.assertEqual(json.loads(self.path.read_bytes())["event"], "relay-expired")

    def test_unverifiable_object_age_never_authorizes_deletion(self):
        old = self.row["LastModified"]
        original = self.path.read_bytes()
        head = self.s.head_object.return_value
        for target in (head, self.row):
            for stamp in (None, old.replace(tzinfo=None), datetime.fromtimestamp(100, timezone.utc)):
                with self.subTest(head=target is head, stamp=stamp):
                    if stamp is None:
                        target.pop("LastModified")
                    else:
                        target["LastModified"] = stamp
                    self.clean()
                    self.s.delete_object.assert_not_called()
                    self.assertEqual(self.path.read_bytes(), original)
                    target["LastModified"] = old

    def test_other_session(self):
        self.s.head_object.return_value["Metadata"]["session"] = "b" * 32
        with self.assertRaises(ValueError):
            self.clean()
        self.s.delete_object.assert_not_called()

    def test_remote_agreement_cannot_override_checkpoint(self):
        for fields in ({"length": 6}, {"length": None}, {"etag": "previous"}):
            with self.subTest(fields=fields):
                state = json.loads(self.path.read_bytes())
                state["window"] = dict(self.win, **fields)
                gc.save(self.path, state)
                with self.assertRaisesRegex(ValueError, "binding"):
                    self.clean()
                self.s.delete_object.assert_not_called()
                self.assertEqual(json.loads(self.path.read_bytes()), state)

    def test_lost_delete_reply_rechecks_before_releasing_reservation(self):
        ledger = self.base / "allowance.json"
        gc.save(ledger, dict(jobs=[self.n], active=self.n))
        self.s.delete_object.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.clean()
        self.assertEqual(json.loads(ledger.read_bytes())["active"], self.n)
        self.assertIn("window", json.loads(self.path.read_bytes()))
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        self.clean()
        self.s.delete_object.assert_called_once_with(Bucket="b", Key=self.key, IfMatch="tag")
        self.assertIsNone(json.loads(ledger.read_bytes())["active"])
        self.assertEqual(json.loads(self.path.read_bytes())["event"], "relay-expired")

    def test_unknown_outcome(self):
        with self.assertRaisesRegex(ValueError, "cleanup-unknown"):
            self.clean()
        self.assertIn("window", json.loads(self.path.read_bytes()))
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        self.clean()
        self.s.delete_object.assert_called_once_with(Bucket="b", Key=self.key, IfMatch="tag")
        self.assertIn("expired_window", json.loads(self.path.read_bytes()))

    def test_retained_release_after_interrupted_checkpoint(self):
        ledger = self.base / "allowance.json"
        grant = dict(
            jobs=[self.n],
            peak=80,
            gross_peak=100,
            retained={self.n: dict(nonce=self.win["nonce"], offset=0, bytes=20)},
        )
        gc.save(ledger, grant)
        self.s.list_objects_v2.side_effect = [
            {"IsTruncated": False, "Contents": [self.row]},
            {"IsTruncated": False},
            {"IsTruncated": False},  # New absence check after the interrupted release.
        ]

        def save_checkpoint(path, data):
            if path == ledger:
                raise OSError()
            original(path, data)

        original = gc.save
        with patch.object(gc, "save", side_effect=save_checkpoint), self.assertRaises(OSError):
            self.clean()
        self.assertEqual(json.loads(ledger.read_bytes()), grant)
        self.clean()
        self.assertEqual(json.loads(ledger.read_bytes())["peak"], 100)
        self.assertEqual(self.s.list_objects_v2.call_count, 3)
        self.assertEqual(self.s.list_multipart_uploads.call_count, 3)
        self.assertEqual(json.loads(self.path.read_bytes())["event"], "relay-expired")
        self.s.delete_object.assert_called_once()

    def test_lost_reservation_save_after_cleanup_does_not_block_next_job(self):
        ledger = self.base / "allowance.json"
        t = 1798682919
        grant = dict(
            start=t,
            end=t + 3600,
            tier="STANDARD",
            peak=500000000,
            a=30,
            b=40,
            active=self.n,
            jobs=[self.n],
        )
        gc.save(ledger, grant)
        state = json.loads(self.path.read_bytes())
        state["event"] = "relay-expired"
        state["expired_window"] = state.pop("window")
        gc.save(self.path, state)
        # The process died after saving verified absence but before releasing
        # the slot. A fresh inventory debit must not restart the pause timer.
        with patch.object(time, "time", return_value=t):
            self.s.list_objects_v2.return_value = {"IsTruncated": False}
            gc.sweep(self.base, lambda: (self.s, "b"), t + 1, daily=True)
        after = json.loads(ledger.read_bytes())
        self.assertIsNone(after["active"])
        self.assertEqual(after["a"], 28)
        self.assertEqual(json.loads(self.path.read_bytes()), state)
        self.s.delete_object.assert_not_called()

    def test_missing_inventory_completeness_does_not_authorize_delete(self):
        self.s.list_multipart_uploads.return_value = {}
        with self.assertRaisesRegex(ValueError, "inventory-truncated"):
            self.clean()
        self.s.delete_object.assert_not_called()
        self.assertIn("window", json.loads(self.path.read_bytes()))

    def test_reencoded_id_requires_matching_query_response(self):
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        self.s.list_multipart_uploads.return_value = {
            "IsTruncated": False,
            "Uploads": [dict(Key=self.key, Initiated=self.row["LastModified"], UploadId="listed")],
        }
        self.s.list_parts.return_value = dict(Key=self.key, IsTruncated=False, UploadId="different")
        self.clean()
        self.s.abort_multipart_upload.assert_not_called()
        self.assertIn("window", json.loads(self.path.read_bytes()))

    def test_active(self):
        with (self.base / (self.n + ".lock")).open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.clean()
        self.s.list_objects_v2.assert_not_called()

    def test_early(self):
        self.now -= 7200
        self.clean()
        self.s.list_objects_v2.assert_not_called()

    def test_other_upload(self):
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        self.s.list_multipart_uploads.return_value = {
            "IsTruncated": False,
            "Uploads": [dict(Key=self.key, Initiated=self.row["LastModified"], UploadId="other")],
        }
        self.clean()
        self.s.abort_multipart_upload.assert_not_called()

    def test_other_key(self):
        self.s.list_objects_v2.return_value = {
            "IsTruncated": False,
            "Contents": [
                dict(self.row, Key="orders/job-test/a"),
                dict(self.row, Key=self.key + ".bak"),
            ],
        }
        self.assertFalse(gc.listing(self.s, "b", gc.PREFIX))

    def test_recover(self):
        self.enterContext(patch.object(dyn, "B", self.base))
        budget = self.enterContext(patch.object(dyn, "Budget")).return_value
        budget.d = {"peak": 500000000}
        budget.check_start.return_value = None
        budget.path = self.base / "allocation"
        d = dict(
            n=self.n,
            url=self.url,
            meta={"size": 5},
            pos=0,
            spec={"width": 100},
            expired_window=dict(self.win, length=5, sha="a" * 64, parts=[1]),
        )
        rpc = Mock(
            side_effect=[
                {"last": "wrong", "offset": 5},
                {"last": "a" * 64, "verified_tail": "a" * 64, "offset": 5},
                dict(
                    url=self.url,
                    size=5,
                    sha256="a" * 64,
                    windows_sha256=dyn.windows_digest([[5, "a" * 64]], 5),
                ),
            ]
        )
        args = d, Mock(), rpc, lambda: (self.s, "b"), Exception
        with self.assertRaisesRegex(ValueError, "expired-offset"):
            dyn.run(*args)
        dyn.run(*args)
        self.assertEqual(d["pos"], 5)
        self.s.create_multipart_upload.assert_not_called()

    def test_different_upload_id_uses_original_bound_handle_and_charges_inventory(self):
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        stamp = self.row["LastModified"]
        state = json.loads(self.path.read_bytes())
        state.update(
            history=[[event, stamp.timestamp()] for event in ("create-intent", "upload-open")],
            spec=dict(step=5, width=5),
            meta=dict(size=5),
        )
        gc.save(self.path, state)
        upload = dict(Key=self.key, Initiated=stamp, UploadId="listed", StorageClass="STANDARD")
        self.s.list_multipart_uploads.side_effect = [
            {"IsTruncated": False, "Uploads": [upload]},
            {"IsTruncated": False},
        ]
        self.s.list_parts.side_effect = lambda **kw: dict(
            Key=self.key, Parts=[], IsTruncated=False, UploadId=kw["UploadId"]
        )
        ledger = self.base / "allowance.json"
        now = 1798682919
        row = dict(
            start=now - 10,
            end=now + 100,
            tier="STANDARD",
            peak=500000000,
            gross_peak=500000005,
            a=30,
            b=40,
            jobs=[self.n],
            active=None,
            retained={self.n: dict(nonce=self.win["nonce"], offset=0, bytes=5)},
        )
        gc.save(ledger, row)
        with patch.object(time, "time", return_value=now):
            gc.clean(
                self.base, self.n, set(), self.now, lambda: (gc.MeteredStore(self.s, ledger), "b")
            )
        self.s.abort_multipart_upload.assert_called_once_with(
            Bucket="b", Key=self.key, UploadId="u"
        )
        after = json.loads(ledger.read_bytes())
        self.assertEqual(after["a"], 23)
        self.assertFalse(after["retained"])
        self.assertEqual(after["peak"], after["gross_peak"])
        self.assertEqual(json.loads(self.path.read_bytes())["event"], "relay-expired")

    def test_unowned_upload_is_never_aborted_based_on_age(self):
        self.s.list_objects_v2.return_value = {"IsTruncated": False}
        self.s.list_multipart_uploads.return_value = {
            "IsTruncated": False,
            "Uploads": [dict(Key=self.key, Initiated=self.row["LastModified"], UploadId="listed")],
        }
        result = gc.reconcile(self.s, "b", self.key, None, self.now + 4 * gc.DAY, 3 * gc.DAY)
        self.assertEqual(result, "unbound")
        self.s.abort_multipart_upload.assert_not_called()

    def test_invalid_budget_cannot_start_inventory(self):
        gc.save(
            self.base / "allowance.json",
            dict(start=1, end=10, tier="STANDARD", peak=500000000, a=30, b=40),
        )
        with self.assertRaisesRegex(ValueError, "budget-expired"):
            gc.sweep(self.base, lambda: (self.s, "b"), self.now, daily=True)
        self.s.list_objects_v2.assert_not_called()
