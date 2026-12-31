"""Fault injection across the real controller, journal, locks and storage budget."""

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import ft_cleanup as gc
from scripts import ft_url as cli
import ft_dynamic as dyn
import ft_reserve as reserve
from ft_public_worker import identity, InputProblem, save


class Missing(Exception):
    response = {"Error": {"Code": "404"}}


class Store:
    def __init__(self):
        self.objects = {}
        self.uploads = {}
        self.created = []
        self.puts = []
        self.aborts = []
        self.truncated = False

    def head_object(self, Key, **kw):
        if Key not in self.objects:
            raise Missing()
        return self.objects[Key]

    def create_multipart_upload(self, Key, Metadata, **kw):
        self.created.append(Key)
        self.uploads[Key] = (Metadata, {})
        return dict(UploadId=Key)

    def list_parts(self, Key, UploadId, **kw):
        assert UploadId == Key
        return dict(
            Key=Key, UploadId=UploadId, IsTruncated=self.truncated,
            Parts=list(self.uploads[Key][1].values()),
        )

    def generate_presigned_url(self, op, Params, **kw):
        if op == "upload_part":
            return (Params["Key"], Params["PartNumber"])
        return Params["Key"]

    def complete_multipart_upload(self, Key, MultipartUpload, **kw):
        metadata, parts = self.uploads.pop(Key)
        assert list(parts) == [p["PartNumber"] for p in MultipartUpload["Parts"]]
        self.objects[Key] = dict(
            Metadata=metadata, ETag="version", ContentLength=sum(p["Size"] for p in parts.values()),
            LastModified=datetime.fromtimestamp(time.time(), timezone.utc),
        )

    def delete_object(self, Key, IfMatch, **kw):
        assert IfMatch == self.objects[Key]["ETag"]
        del self.objects[Key]

    def abort_multipart_upload(self, Key, **kw):
        self.aborts.append(Key)
        del self.uploads[Key]

    def list_multipart_uploads(self, **kw):
        return dict(
            Uploads=[dict(Key=k, UploadId=k) for k in self.uploads if k.startswith(kw["Prefix"])],
            IsTruncated=False,
        )


class Recovery(unittest.TestCase):
    size_a = 130 * dyn.Mi

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, attr in [(dyn, "B"), (reserve, "B"), (cli, "A")]:
            self.enterContext(patch.object(module, attr, self.root))
        self.now = 1798682919
        self.enterContext(patch.object(time, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(time, "sleep", side_effect=self.advance))
        self.a, self.b = "https://example.org/a", "https://example.org/b"
        self.sizes = {self.a: self.size_a, self.b: 1024}
        reserve.reserve_groups(
            {"one": [(self.a, self.sizes[self.a])], "two": [(self.b, self.sizes[self.b])]},
            600000000,
            500,
            500,
            7200,
        )
        self.store = Store()
        self.offsets = {self.a: 0, self.b: 0}
        self.send_errors = []
        self.probe_errors = []
        self.changed = False
        self.delivered = []
        self.calls = []

    def advance(self, seconds):
        self.now += seconds

    def rpc(self, role, q):
        op, url = q["op"], q["url"]
        self.calls.append((role, op))
        self.assertEqual(role, "window" if op in ("probe", "send") else "sink")
        if op == "probe":
            if self.probe_errors:
                reason = self.probe_errors.pop(0)
                if reason:
                    return {"error": reason}
            tag = '"other"' if self.changed else '"fixed"'
            return dict(tag=tag, size=self.sizes[url], space=10**9, expected=None)
        if op == "space":
            room = dict(offset=self.offsets[url], space=10**9)
            if "checkpoint" in q and self.offsets[url] > q["pos"]:
                room.update(last="b" * 64, verified_tail="b" * 64)
            return room
        if op == "send":
            parts = []
            for i, p in enumerate(q["parts"], 1):
                tag = '"%032x"' % i
                if i == 2 and self.send_errors:
                    return dict(error=self.send_errors.pop(0))
                if "done" in p:
                    if p["done"] != tag:
                        return dict(error="part-changed")
                else:
                    key, number = p["cap"]
                    self.assertEqual(i, number)
                    size = min(q["step"], q["length"] - (i - 1) * q["step"])
                    self.store.uploads[key][1][i] = dict(PartNumber=i, ETag=tag, Size=size)
                    self.store.puts.append((url, i))
                parts.append(dict(PartNumber=i, ETag=tag))
            return dict(parts=parts, sha="b" * 64, length=q["length"])
        if op == "sink":
            self.assertEqual(q["pos"], self.offsets[url])
            self.offsets[url] += q["length"]
            return {"offset": self.offsets[url]}
        self.assertEqual(op, "finish")
        self.delivered.append(url)
        return dict(
            url=url, size=self.offsets[url], sha256="a" * 64, windows_sha256=q["windows_sha256"]
        )

    def run_job(self, url):
        path = self.root / (identity(url) + ".json")
        d = (
            json.loads(path.read_bytes())
            if path.exists()
            else dict(n=identity(url), url=url, route="r2", event="new", history=[])
        )

        def log(event):
            d["event"] = event
            d["history"].append([event, self.now])
            save(path, d)

        dyn.run(d, log, self.rpc, lambda: (self.store, "fixture"), Missing)
        return d

    def grant(self):
        return json.loads((self.root / "allowance.json").read_bytes())

    def test_sink_failure_pins_version_for_retry_and_expiry(self):
        # Keep the synthetic allocation valid across the full inactivity interval.
        self.now -= 2 * gc.DAY
        grant = self.grant()
        grant["start"] = self.now
        save(self.root / "allowance.json", grant)
        rpc = self.rpc

        def fail_sink(role, q):
            if q["op"] == "sink":
                return {"error": "sink-unavailable"}
            return rpc(role, q)

        with patch.object(self, "rpc", fail_sink):
            with self.assertRaisesRegex(InputProblem, "sink-unavailable"):
                self.run_job(self.b)
        job = identity(self.b)
        path = self.root / (job + ".json")
        checkpoint = json.loads(path.read_bytes())
        self.assertEqual(checkpoint["window"].get("etag"), "version")
        key, obj = next(iter(self.store.objects.items()))
        obj["ETag"] = "replacement"
        with self.assertRaisesRegex(InputProblem, "binding"):
            self.run_job(self.b)
        self.assertEqual(self.offsets[self.b], 0)
        modified = datetime.fromtimestamp(self.now, timezone.utc)

        def inventory(**kwargs):
            return dict(
                IsTruncated=False,
                Contents=[
                    dict(Key=k, Size=v["ContentLength"], ETag=v["ETag"], LastModified=modified)
                    for k, v in self.store.objects.items()
                ],
            )

        os.utime(path, (self.now, self.now))
        self.advance(gc.DAY + 1)

        def clean():
            gc.sweep(self.root, lambda: (self.store, "fixture"), self.now, daily=True)

        with patch.object(self.store, "list_objects_v2", inventory, create=True):
            with self.assertRaisesRegex(InputProblem, "review-required"):
                clean()
            self.assertIn(key, self.store.objects)
            self.assertEqual(self.grant()["active"], job)
            obj["ETag"] = "version"
            clean()
        self.assertFalse(self.store.objects)
        self.assertIsNone(self.grant()["active"])
        self.assertEqual(json.loads(path.read_bytes())["event"], "relay-expired")
        self.assertFalse(self.delivered)

    def test_recovers_first_part_once(self):
        self.probe_errors = ["ConnectionRefusedError"]
        self.send_errors = ["short-source"]
        self.run_job(self.a)
        self.assertEqual(self.delivered, [self.a])
        self.assertEqual(self.store.puts, [(self.a, i) for i in (1, 2, 3)])
        self.assertEqual(len(self.store.created), 1)
        self.assertIsNone(self.grant()["active"])

    def test_repeated_short_read_releases_executor_keeps_storage_and_resumes(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.run_job(self.a)
        g = self.grant()
        self.assertIsNone(g["active"])
        self.assertEqual(g["gross_peak"], g["peak"] + self.sizes[self.a])
        self.assertEqual(g["retained"][identity(self.a)]["bytes"], self.sizes[self.a])
        self.assertEqual(self.offsets[self.a], 0)
        self.assertFalse(self.store.aborts)
        self.assertLess(g["a"], 500)
        status = cli.transfer(self.a, None, "budget")
        self.assertEqual(status["reason"], "retry-pending")
        self.assertNotIn(self.a, str(status))
        self.assertNotIn(identity(self.a), str(status))
        with self.assertRaisesRegex(InputProblem, "retry-pending"):
            self.run_job(self.a)
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.b])
        self.assertLess(self.grant()["a"], g["a"])
        self.advance(301)
        self.run_job(self.a)
        self.assertEqual(self.delivered, [self.b, self.a])
        self.assertFalse(self.grant()["retained"])
        self.assertEqual(self.store.puts.count((self.a, 1)), 1)
        self.assertEqual(len(self.store.created), 2)

    def test_untrusted_retry_delay_cannot_clear_inflight_puts(self):
        normal = self.rpc
        bad_reply = {"error": "source-unavailable"}

        def malformed(role, request):
            if request["op"] == "send":
                return bad_reply
            return normal(role, request)

        self.rpc = malformed
        with self.assertRaisesRegex(InputProblem, "worker-invalid-retry"):
            self.run_job(self.a)
        self.assertEqual(self.grant()["active"], identity(self.a))
        state = json.loads((self.root / (identity(self.a) + ".json")).read_bytes())
        self.assertEqual(state["event"], "parts-requested")
        self.assertTrue(state["window"]["inflight"])
        self.assertNotIn("retry", state)
        self.assertFalse(self.store.aborts)

    def test_reprobe_throttle_preserves_charged_window_until_resumption(self):
        self.send_errors = ["short-source"]
        normal = self.rpc

        def throttle(role, request):
            if self.store.puts and request["op"] == "probe":
                return {"error": "source-throttled", "retry_after": 600}
            return normal(role, request)

        with patch.object(self, "rpc", side_effect=throttle):
            with self.assertRaisesRegex(InputProblem, "source-throttled"):
                self.run_job(self.a)
        self.assertIsNone(self.grant()["active"])
        self.assertEqual(self.grant()["retained"][identity(self.a)]["bytes"], self.sizes[self.a])
        self.assertEqual(cli.transfer(self.a, None, "status")["next_retry"], self.now + 600)
        self.run_job(self.b)
        self.advance(600)
        self.run_job(self.a)
        self.assertEqual(self.store.puts.count((self.a, 1)), 1)
        self.assertEqual(self.delivered, [self.b, self.a])

    def test_probe_failure_during_resume_is_bounded(self):
        self.send_errors = ["short-source"]
        self.probe_errors = [None, "ConnectionRefusedError", "TimeoutError"]
        with self.assertRaisesRegex(InputProblem, "TimeoutError"):
            self.run_job(self.a)
        self.assertIsNone(self.grant()["active"])
        self.assertEqual(self.store.puts, [(self.a, 1)])
        self.run_job(self.b)

    def test_denied_during_send_parks_confirmed_bytes_and_unblocks_other_job(self):
        self.send_errors = ["source_access_denied"]
        with self.assertRaisesRegex(InputProblem, "source_access_denied"):
            self.run_job(self.a)
        g = self.grant()
        self.assertIsNone(g["active"])
        self.assertEqual(g["retained"][identity(self.a)]["bytes"], self.sizes[self.a])
        status = cli.transfer(self.a, None, "status")
        self.assertEqual(status["failure"], "source-denied")
        self.assertEqual(status["reason"], "source_access_denied")
        self.assertEqual(status["verified_bytes"], 0)
        self.assertNotIn("next_retry", status)
        self.assertFalse(self.store.aborts)
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.b])
        self.assertEqual(self.store.puts.count((self.a, 1)), 1)

    def test_source_change_during_retry_releases_slot_without_losing_evidence(self):
        self.send_errors = ["short-source"]
        self.probe_errors = [None, "source_changed"]
        with self.assertRaisesRegex(InputProblem, "source_changed"):
            self.run_job(self.a)
        status = cli.transfer(self.a, None, "status")
        self.assertEqual(status["failure"], "integrity")
        self.assertNotIn("next_retry", status)
        self.assertTrue(self.store.uploads)
        self.assertIsNone(self.grant()["active"])
        self.assertEqual(cli.transfer(self.a, None, "budget")["reason"], "source_changed")
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.b])

    def test_status_exposes_bounded_backoff_without_private_metadata(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.run_job(self.a)
        status = cli.transfer(self.a, None, "status")
        self.assertEqual(status["failure"], "source-truncated")
        self.assertEqual(status["reason"], "short-source")
        self.assertEqual(status["next_retry"], self.now + 300)
        self.assertEqual(status["attempt"], 3)
        self.assertNotIn(self.a, str(status))
        self.assertNotIn(self.store.created[0], str(status))

    def test_lost_empty_abort_reply_does_not_replay_after_backoff(self):
        rpc = self.rpc

        def refuse(role, q):
            if q["op"] == "send":
                return {"error": "source-connection"}
            return rpc(role, q)

        with (
            patch.object(self, "rpc", refuse),
            patch.object(self.store, "abort_multipart_upload", side_effect=TimeoutError()) as abort,
        ):
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.run_job(self.a)
            self.advance(301)
            status = cli.transfer(self.a, None, "status")
            self.assertEqual(status["reason"], "cleanup-unknown")
            self.assertNotIn("next_retry", status)
            self.assertEqual(
                cli.transfer(self.a, None, "budget")["recovery"], "reconcile-object-and-upload"
            )
            peer = cli.transfer(self.b, None, "budget")
            self.assertEqual(peer["reason"], "reservation-busy")
            self.assertNotIn(identity(self.a), str(peer))
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.run_job(self.a)
            abort.assert_called_once()
            self.assertEqual(self.grant()["active"], identity(self.a))

    def test_unclassified_timeout_during_send_does_not_retry(self):
        self.send_errors = ["TimeoutError"]
        with self.assertRaisesRegex(InputProblem, "TimeoutError"):
            self.run_job(self.a)
        with self.assertRaisesRegex(InputProblem, "part-outcome-unknown"):
            self.run_job(self.a)
        self.assertEqual(self.store.puts, [(self.a, 1)])
        self.assertFalse(self.store.aborts)

    def test_unknown_put_is_not_replayed(self):
        self.send_errors = ["part-outcome-unknown"]
        with self.assertRaisesRegex(InputProblem, "part-outcome-unknown"):
            self.run_job(self.a)
        with self.assertRaisesRegex(InputProblem, "part-outcome-unknown"):
            self.run_job(self.a)
        self.assertEqual(self.store.puts, [(self.a, 1)])
        self.assertEqual(cli.transfer(self.b, None, "budget")["reason"], "reservation-busy")
        self.assertFalse(self.store.aborts)

    def test_parked_upload_rejects_version_change(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaises(InputProblem):
            self.run_job(self.a)
        self.advance(301)
        self.changed = True
        with self.assertRaisesRegex(InputProblem, "source-changed"):
            self.run_job(self.a)
        self.assertEqual(self.store.puts, [(self.a, 1)])
        self.assertFalse(self.store.aborts)
        self.assertFalse(self.delivered)
        self.assertIsNone(self.grant()["active"])
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.b])

    def test_window_cap_applies_only_to_new_plans(self):
        with patch.dict("os.environ", FT_RELAY_WINDOW_MIB="32"):
            d = self.run_job(self.a)
        self.assertEqual([w[1] // dyn.Mi for w in d["windows"]], [32, 32, 32, 32, 2])
        self.assertEqual(d["spec"]["step"], 32 * dyn.Mi)
        self.assertEqual(len(self.store.created), 5)
        self.assertEqual(len(self.store.puts), 5)
        with patch.dict("os.environ", FT_RELAY_WINDOW_MIB="1"):
            with self.assertRaisesRegex(InputProblem, "invalid-window-limit"):
                self.run_job(self.b)

    def test_partial_inventory_is_not_empty(self):
        self.store.truncated = True
        with self.assertRaisesRegex(InputProblem, "inventory-unknown"):
            self.run_job(self.a)
        self.assertFalse(self.store.aborts)
        self.assertFalse(self.store.puts)

    def test_reentry_uses_remaining_approved_geometry_for_admission(self):
        grant = self.grant()
        grant["a"] = 20
        save(self.root / "allowance.json", grant)
        n = identity(self.a)
        save(
            self.root / (n + ".json"),
            dict(
                n=n,
                url=self.a,
                meta=dict(size=self.sizes[self.a]),
                spec=dict(width=32 * dyn.Mi, step=32 * dyn.Mi),
                pos=32 * dyn.Mi,
                event="window-closed",
                route="r2",
            ),
        )
        self.assertEqual(dyn.reservation_status(n)["reason"], "operations-exhausted")
        with self.assertRaisesRegex(InputProblem, "operations-exhausted"):
            self.run_job(self.a)
        self.assertFalse(self.calls)
        self.assertEqual(grant, self.grant())

    def test_month_rollover_carries_binding_and_cannot_recredit(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaises(InputProblem):
            self.run_job(self.a)
        old = self.grant()
        self.now = 1798761601
        self.assertEqual(cli.transfer(self.a, None, "budget")["reason"], "budget-expired")
        kw = dict(previous_end=old["end"], byte_months=600000000, a=50, b=65, seconds=7200)
        reserve.renew(**kw)
        new = self.grant()
        for k in ("jobs", "retained", "scope"):
            self.assertEqual(old[k], new[k])
        self.assertEqual(new["periods"][-1]["a"], old["a"])
        with self.assertRaisesRegex(InputProblem, "stale-renewal"):
            reserve.renew(**kw)
        self.run_job(self.a)
        self.assertEqual(self.store.puts.count((self.a, 1)), 1)

    def test_stale_grant_cannot_refund_other_jobs_operations(self):
        stale = dyn.Budget(identity(self.a))
        self.run_job(self.b)
        after = self.grant()
        with self.assertRaisesRegex(InputProblem, "ledger-changed"):
            stale.spend(a=1)
        self.assertEqual(after, self.grant())

    def test_no_replay_without_a_known_legacy_outcome(self):
        self.partial_upload()
        path = self.root / (identity(self.a) + ".json")
        d = json.loads(path.read_bytes())
        d["event"] = "parts-requested"
        save(path, d)
        before = self.grant()
        with self.assertRaisesRegex(InputProblem, "part-outcome-unknown"):
            self.run_job(self.a)
        self.assertEqual(self.grant(), before)
        self.assertEqual(self.store.puts, [(self.a, 1)])

    def interrupt_final_release(self):
        def crash(path, state):
            if state.get("active") is None and self.offsets[self.a] == self.sizes[self.a]:
                raise InterruptedError("ledger release")
            save(path, state)

        with patch.object(dyn, "save", side_effect=crash):
            with self.assertRaisesRegex(InterruptedError, "ledger release"):
                self.run_job(self.a)
        self.assertEqual(self.grant()["active"], identity(self.a))
        self.assertFalse(self.store.objects)
        self.assertFalse(self.delivered)
        path = self.root / (identity(self.a) + ".json")
        self.assertEqual(json.loads(path.read_bytes())["event"], "window-closed")
        return path

    def test_closed_window_recovers_slot_before_finish(self):
        self.interrupt_final_release()
        before = self.grant()
        self.calls.clear()
        self.run_job(self.a)
        self.assertEqual(self.calls, [("sink", "finish")])
        self.assertEqual(self.grant(), dict(before, active=None))
        self.assertEqual(len(self.store.created), 1)
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.a, self.b])

    def test_closed_window_releases_without_new_storage_operations(self):
        self.interrupt_final_release()
        exhausted = dict(self.grant(), a=0, b=0)
        save(self.root / "allowance.json", exhausted)
        self.assertTrue(dyn.reservation_status(identity(self.a))["allowed"])
        self.assertEqual(self.grant(), exhausted)
        self.calls.clear()
        self.run_job(self.a)
        self.assertEqual(self.calls, [("sink", "finish")])
        self.assertEqual(self.grant(), dict(exhausted, active=None))
        self.assertEqual(dyn.reservation_status(identity(self.b))["reason"], "operations-exhausted")

    def test_expired_closed_window_cannot_resume(self):
        self.interrupt_final_release()
        before = self.grant()
        self.advance(7201)
        self.calls.clear()
        self.assertEqual(dyn.reservation_status(identity(self.a))["reason"], "budget-expired")
        with self.assertRaisesRegex(InputProblem, "budget-expired"):
            self.run_job(self.a)
        self.assertFalse(self.calls)
        self.assertEqual(self.grant(), before)

    def test_inconsistent_closed_window_keeps_slot(self):
        path = self.interrupt_final_release()
        before = self.grant()
        record = json.loads(path.read_bytes())
        self.calls.clear()
        for windows in ([], [[1, self.size_a, "b" * 64, 3]], [[0, self.size_a, "", 3]]):
            save(path, dict(record, windows=windows))
            self.assertEqual(dyn.reservation_status(identity(self.a))["reason"], "lost-checkpoint")
            with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
                self.run_job(self.a)
            self.assertEqual(self.grant(), before)
            self.assertFalse(self.calls)

    def test_close_cannot_hide_pending_or_inconsistent_prior_windows(self):
        path = self.interrupt_final_release()
        before = self.grant()
        record = json.loads(path.read_bytes())
        length = record["pos"] // 2
        rows = [[1, length, "b" * 64, 1], [length, record["pos"] - length, "c" * 64, 1]]
        self.calls.clear()
        for updates in (dict(window={}), dict(windows=rows), dict(pos=record["pos"] + 1)):
            with self.subTest(updates=updates):
                save(path, dict(record, **updates))
                self.assertEqual(
                    dyn.reservation_status(identity(self.a))["reason"], "lost-checkpoint"
                )
                with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
                    self.run_job(self.a)
                self.assertEqual(self.grant(), before)
                self.assertFalse(self.calls)

    def test_lost_sink_reply_reenters_same_checkpoint(self):
        rpc = self.rpc
        checkpoints = {}

        def accept(role, q):
            if q["op"] == "sink":
                key = q["pos"], q["sha"], q["length"]
                if key in checkpoints:
                    return checkpoints[key]
                checkpoints[key] = rpc(role, q)
                raise TimeoutError()
            return rpc(role, q)

        self.rpc = accept
        with self.assertRaises(TimeoutError):
            self.run_job(self.a)
        self.assertFalse(self.delivered)
        self.run_job(self.a)
        self.assertEqual(self.calls.count(("sink", "sink")), 1)
        self.assertEqual(self.delivered, [self.a])
        self.assertEqual(len(self.store.created), 1)

    def test_concurrent_reentry(self):
        with (self.root / "window.lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.run_job(self.a)
        self.assertFalse(self.calls)

    def test_per_job_dispatch_and_legacy_queue(self):
        import ft_queue

        self.send_errors = ["short-source"] * 3
        with self.assertRaises(InputProblem):
            self.run_job(self.a)
        a, b = identity(self.a), identity(self.b)
        records = {a: json.loads((self.root / (a + ".json")).read_bytes())}
        allowed, blocked = ft_queue.candidates([a, b], lambda n: records.get(n, {}))
        self.assertEqual((allowed, blocked), ([b], {a: "retry-pending"}))
        self.advance(301)
        self.assertEqual(ft_queue.ready(a, records[a]), "ok")
        self.assertEqual(ft_queue.ready(a, dict(event="parts-requested")), "review")
        self.assertEqual(ft_queue.ready(b, dict(route="direct")), "direct-paused")
        with patch.object(cli, "rpc") as rpc:
            with self.assertRaises(PermissionError):
                ft_queue.transfer(cli, "https://example.org/not-approved")
        rpc.assert_not_called()

    def test_expired_budget_no_external_calls(self):
        self.advance(7201)
        with self.assertRaisesRegex(InputProblem, "budget-expired"):
            self.run_job(self.a)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.store.created)

    def test_missing_merge_reply_requires_proof(self):
        with patch.object(
            self.store, "complete_multipart_upload", side_effect=TimeoutError()
        ) as merge:
            with self.assertRaises(TimeoutError):
                self.run_job(self.a)
            with self.assertRaisesRegex(InputProblem, "completion-unknown"):
                self.run_job(self.a)
            self.assertEqual(merge.call_count, 1)
        self.assertFalse(self.delivered)

    def test_abort_ack_loss_rechecks_absence_before_restarting(self):
        abort = self.store.abort_multipart_upload
        rpc = self.rpc

        def fail_source(role, q):
            if q["op"] == "send":
                return {"error": "short-source"}
            return rpc(role, q)

        def lost(**kwargs):
            abort(**kwargs)
            raise TimeoutError()

        with (
            patch.object(self, "rpc", side_effect=fail_source),
            patch.object(self.store, "abort_multipart_upload", side_effect=lost),
        ):
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.run_job(self.b)
        self.assertEqual(self.grant()["active"], identity(self.b))
        self.advance(301)
        with patch.object(self.store, "list_multipart_uploads", return_value={}):
            with self.assertRaisesRegex(InputProblem, "cleanup-unknown"):
                self.run_job(self.b)
        self.assertEqual(self.grant()["active"], identity(self.b))
        self.assertEqual(len(self.store.created), 1)
        self.run_job(self.b)
        self.assertEqual(len(self.store.aborts), 1)
        self.assertEqual(self.delivered, [self.b])
        self.assertEqual(self.store.puts, [(self.b, 1)])
        self.assertIsNone(self.grant()["active"])

    def test_lost_delete_reply_resumes_from_confirmed_sink(self):
        delete = self.store.delete_object

        def lost(**kw):
            delete(**kw)
            raise TimeoutError()

        with patch.object(self.store, "delete_object", side_effect=lost):
            with self.assertRaises(TimeoutError):
                self.run_job(self.a)
        self.assertEqual(self.grant()["active"], identity(self.a))
        self.run_job(self.a)
        self.assertEqual(self.calls.count(("sink", "sink")), 1)
        self.assertEqual(self.delivered, [self.a])

    def test_digest_conflict_no_new_data(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaises(InputProblem):
            self.run_job(self.a)
        self.advance(301)
        self.store.uploads[self.store.created[0]][1][1]["ETag"] = '"' + "e" * 32 + '"'
        with self.assertRaisesRegex(InputProblem, "part-changed"):
            self.run_job(self.a)
        self.assertFalse(self.store.aborts)
        self.assertEqual(self.store.puts, [(self.a, 1)])

    def test_extra_part_in_parked_prefix_does_not_reclaim_slot(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.run_job(self.a)
        self.advance(301)
        before = self.grant()
        self.store.uploads[self.store.created[0]][1][2] = dict(
            PartNumber=2, Size=64 * dyn.Mi, ETag='"%032x"' % 2
        )
        with self.assertRaisesRegex(InputProblem, "late-part"):
            self.run_job(self.a)
        self.assertEqual(self.grant()["retained"], before["retained"])
        self.assertIsNone(self.grant()["active"])
        self.assertEqual(self.store.puts, [(self.a, 1)])
        self.assertFalse(self.store.aborts)
        self.run_job(self.b)
        self.assertEqual(self.delivered, [self.b])

    def test_new_budget_with_lower_limit_cannot_hide_retained_bytes(self):
        self.send_errors = ["short-source"] * 3
        with self.assertRaises(InputProblem):
            self.run_job(self.a)
        old = self.grant()
        self.now = 1798761601
        with self.assertRaisesRegex(InputProblem, "pending-storage"):
            reserve.renew(previous_end=old["end"], byte_months=20000000, a=10, b=10, seconds=7200)
        self.assertEqual(self.grant(), old)

    def partial_upload(self):
        from ft_recovery import prefix_proof

        self.send_errors = ["short-source"] * 3
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.run_job(self.a)
        self.advance(301)
        d = json.loads((self.root / (identity(self.a) + ".json")).read_bytes())
        parts = self.store.uploads[self.store.created[0]][1]
        return prefix_proof(d, {i: part["ETag"] for i, part in parts.items()})

    def test_bound_prefix_reuses_upload_without_retransmitting_first_part(self):
        proof = self.partial_upload()
        with patch.dict("os.environ", FT_RESUME_PREFIX_PROOF=proof):
            d = self.run_job(self.a)
        self.assertEqual(d["windows"][0][:2], [0, 64 * dyn.Mi])
        self.assertEqual(d["windows"][1][:2], [64 * dyn.Mi, 32 * dyn.Mi])
        self.assertEqual([w[0] // dyn.Mi for w in d["windows"]], [0, 64, 96, 128])
        self.assertEqual([w[1] // dyn.Mi for w in d["windows"]], [64, 32, 32, 2])
        self.assertEqual(len(self.store.puts), 4)
        self.assertEqual(len(set(self.store.created)), len(self.store.created))
        self.assertFalse(self.store.aborts)
        self.assertEqual(self.delivered, [self.a])

    def test_prefix_cannot_drop_a_new_part(self):
        proof = self.partial_upload()
        parts = self.store.uploads[self.store.created[0]][1]
        parts[2] = dict(PartNumber=2, ETag='"' + "a" * 32 + '"', Size=64 * dyn.Mi)
        with patch.dict("os.environ", FT_RESUME_PREFIX_PROOF=proof):
            with self.assertRaisesRegex(InputProblem, "prefix-binding"):
                self.run_job(self.a)
        self.assertEqual(len(parts), 2)
        self.assertFalse(self.store.objects)
        self.assertFalse(self.store.aborts)
        self.assertFalse(self.delivered)

    def test_prefix_lost_merge_reply_restarts_correctly(self):
        proof = self.partial_upload()
        complete = self.store.complete_multipart_upload

        def merge(**kw):
            complete(**kw)
            raise TimeoutError()

        with (
            patch.dict("os.environ", FT_RESUME_PREFIX_PROOF=proof),
            patch.object(self.store, "complete_multipart_upload", side_effect=merge),
        ):
            with self.assertRaises(TimeoutError):
                self.run_job(self.a)
        d = self.run_job(self.a)
        self.assertEqual(d["windows"][0][:2], [0, 64 * dyn.Mi])
        self.assertEqual(self.delivered, [self.a])
        self.assertEqual(len(self.store.created), 4)


class GroupRotation(unittest.TestCase):
    def setUp(self):
        from ft_queue import DispatchRound

        self.new_round = DispatchRound
        self.groups = {"large": ["first", "next"], "small": ["paused"]}
        self.previous = {"first": {"last": 10}, "next": {"last": 100}, "paused": {"last": 50}}

    def test_most_recent_member_decides_turn_across_restarts(self):
        turn = self.new_round(self.previous)
        self.assertEqual(turn.ordered(self.groups, self.groups.get), ["small", "large"])
        launches = []
        turn.start(launches.append, "paused")
        with self.assertRaisesRegex(BlockingIOError, "relay-busy"):
            turn.start(launches.append, "next")
        self.assertEqual(launches, ["paused"])
        self.previous["paused"]["last"] = 101
        again = self.new_round(json.loads(json.dumps(self.previous)))
        self.assertEqual(again.ordered(self.groups, self.groups.get), ["large", "small"])

    def test_group_with_failed_preflight_does_not_take_turn(self):
        turn = self.new_round(self.previous)
        calls = []
        for group in turn.ordered(self.groups, self.groups.get):
            if group == "small":
                continue
            turn.start(calls.append, self.groups[group][0])
        self.assertEqual(calls, ["first"])

    def test_same_timestamp_uses_stable_order(self):
        turn = self.new_round({})
        self.assertEqual(turn.ordered(self.groups, self.groups.get), list(self.groups))
        self.assertFalse(turn.dispatched)
