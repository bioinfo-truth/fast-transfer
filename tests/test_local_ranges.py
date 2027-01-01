"""Offline HTTP range, route policy and recovery drills."""

import hashlib
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import download, local_jobs, local_routes, segments
from fast_transfer.intake import InputProblem
from fast_transfer.safe_http import SourceHTTPStatus
from test_safe_download import Response

CHUNK = 65536
PAYLOAD = bytes(range(251)) * 1047
PRIMARY = "https://primary.example.org/data"
BACKUP = "https://mirror.example.org/data"


class Ranges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "batch"
        self.paths = []
        self.tag = '"snapshot-1"'
        self.transform = lambda url, start, body, headers: Response(body, 206, headers)
        self.fault = None
        for context in [
            patch.object(download, "open_public", side_effect=self.open),
            patch(
                "fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=20 * 1024**3)
            ),
        ]:
            context.start()
            self.addCleanup(context.stop)

    def setup_job(self, **changes):
        entry = dict(
            name="file",
            url=PRIMARY,
            size=len(PAYLOAD),
            sha256=hashlib.sha256(PAYLOAD).hexdigest(),
            source=dict(
                kind="https",
                version="1",
                checksum_origin="provided",
                access="public",
                record_url=PRIMARY,
            ),
        )
        policy = dict(connections=1, chunk_bytes=CHUNK, retries=0, route="auto", mirrors={})
        policy.update(changes)
        local_jobs.submit_manifest(
            self.dest,
            dict(schema_version=2, scope="local", files=[entry]),
            len(PAYLOAD),
            60,
            transfer=policy,
        )
        self.job = local_jobs.Job(self.dest)
        self.note = segments.marker(self.job, entry)
        self.stage = self.job.parts / entry["name"]

    def open(self, url, deadline, *, byte_range=None, if_match=None):
        self.paths.append((url, byte_range, if_match))
        if self.fault:
            self.fault(url, byte_range, if_match)
        if not byte_range:
            return Response(PAYLOAD), MagicMock(), 0
        start, end = byte_range
        headers = {
            "Content-Length": str(end - start + 1),
            "Content-Range": f"bytes {start}-{end}/{len(PAYLOAD)}",
            "ETag": self.tag,
        }
        return self.transform(url, start, PAYLOAD[start : end + 1], headers), MagicMock(), 0

    def assert_done(self, result):
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual((self.dest / "file").read_bytes(), PAYLOAD)
        self.assertFalse(self.note.exists())
        self.assertFalse(self.stage.exists())

    def interrupt(self, action="pause"):
        def observer(entry, n, i, checking):
            if n == CHUNK:
                local_jobs.Job(self.dest).control(action)

        return self.job.execute("run", observer)

    def test_speed_and_eta_exclude_previous_attempt_and_local_recheck(self):
        from fast_transfer import local_control, local_board, local_mcp, cli

        self.setup_job()
        self.assertEqual(self.interrupt()["state"], "paused")
        offset = local_jobs.read(self.note)["offset"]
        seen = []
        clock = [100.0]

        def advance(*args):
            clock[0] += 1.0

        def record(entry, n, index, checking):
            row = self.job.control("status")
            self.assertEqual(row["current_bytes"], n)
            if checking:
                self.assertNotIn("bytes_per_second", row)
                self.assertEqual(row["files"][0]["phase"], "checking")
            elif offset < n < len(PAYLOAD):
                # A pending range may cause an extra progress tick before its
                # bytes are committed. Count only the observed prefix delta.
                rate = int((n - offset) / (clock[0] - 100))
                self.assertEqual(row["bytes_per_second"], rate)
                self.assertEqual(row["eta_seconds"], (len(PAYLOAD) - n + rate - 1) // rate)
                self.assertEqual(local_mcp.snapshot(row)["bytes_per_second"], rate)
                line = local_control.rate_line(row, cli.size)
                rows, _ = local_board.details(
                    dict(row, label="sample", active_size=len(PAYLOAD)), cli.size, 80, False
                )
                self.assertIn(line, [r[1] for r in rows])
            seen.append((n, checking))

        self.fault = advance
        with patch("fast_transfer.local_jobs.time.monotonic", side_effect=lambda: clock[0]):
            result = self.job.execute("resume", record)
        self.assertEqual(seen[0], (offset, True))
        self.assertEqual(result["state"], "complete")
        self.assertNotIn("bytes_per_second", result)
        self.assertNotIn("eta_seconds", result)
        self.assertEqual(result["files"][0]["transfer"]["resumed_bytes"], offset)
        seen.clear()
        self.job.execute("retry", record)
        self.assertTrue(seen and all(checking for _, checking in seen))

    def test_malformed_checkpoint_is_isolated_on_fresh_run_and_resume(self):
        from fast_transfer import local_report
        from shutil import rmtree

        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.setup_job()
                entries = self.job.entries
                spec = self.job.spec
                second = dict(entries[0], name="second")
                rmtree(self.dest)
                local_jobs.submit_manifest(
                    self.dest,
                    dict(schema_version=2, scope="local", files=[entries[0], second]),
                    len(PAYLOAD),
                    60,
                    transfer=spec["transfer"],
                )
                job = local_jobs.Job(self.dest)
                if interrupted:
                    with job.locked() as record:
                        record.update(state="running", active=0)
                        local_jobs.save(job.path, record)
                self.note.write_text("{bad")
                self.note.chmod(0o600)
                self.stage.write_bytes(b"unknown owner")
                self.stage.chmod(0o600)
                result = job.execute("resume" if interrupted else "run")
                self.assertEqual((result["state"], result["completed"]), ("partial", 1))
                self.assertEqual(result["files"][0]["reason"], "invalid_range_checkpoint")
                self.assertEqual(result["files"][1]["phase"], "verified")
                self.assertEqual(self.stage.read_bytes(), b"unknown owner")
                self.assertEqual(self.note.read_text(), "{bad")
                self.assertEqual(local_report.verify(job)["completed"], 1)
                calls_before = len(self.paths)
                self.assertEqual(job.execute("retry")["state"], "partial")
                self.assertEqual(len(self.paths), calls_before)
                self.note.unlink()
                self.stage.unlink()
                self.assertEqual(job.execute("retry")["state"], "complete")
                self.assertEqual((job.root / "second").read_bytes(), PAYLOAD)
                rmtree(self.dest)

    def test_no_rate_before_a_measurement_interval_or_at_completion(self):
        progress = MagicMock()
        with patch("fast_transfer.local_jobs.time.monotonic", side_effect=[0, 0.1, 0.5, 1, 1.2]):
            meter = local_jobs.TransferProgress(100, progress)
            meter(10)
            meter(20)
            meter(41)
            meter(100)
        self.assertEqual([c.kwargs["rate"] for c in progress.call_args_list], [None, 40, 41, None])

    def test_confirmed_prefix_survives_pause_and_crash_tail_is_truncated(self):
        self.setup_job()
        self.assertEqual(self.interrupt()["state"], "paused")
        offset = local_jobs.read(self.note)["offset"]
        self.assertGreaterEqual(offset, CHUNK)
        self.assertLess(offset, len(PAYLOAD))
        with self.stage.open("ab") as f:
            f.write(b"uncommitted bytes")
        self.paths.clear()
        result = local_jobs.Job(self.dest).execute("resume")
        self.assert_done(result)
        self.assertEqual(self.paths[0][1][0], offset)
        self.assertTrue(all(call[2] == self.tag for call in self.paths))
        self.assertEqual(result["files"][0]["transfer"]["resumed_bytes"], offset)

    def test_changed_tag_invalidates_previous_partial_without_publishing(self):
        self.setup_job()
        self.interrupt()
        self.tag = '"other-version"'
        result = self.job.execute("resume")
        self.assertEqual(result["files"][0]["reason"], "source_changed")
        self.assertFalse(self.stage.exists())
        self.assertFalse(self.note.exists())
        self.assertFalse((self.dest / "file").exists())
        self.assert_done(self.job.execute("retry"))

    def test_changed_partial_rejected_before_any_request(self):
        self.setup_job()
        self.interrupt()
        with self.stage.open("r+b") as f:
            f.write(b"corrupt")
        calls = len(self.paths)
        result = self.job.execute("resume")
        self.assertEqual(result["files"][0]["reason"], "local_partial_changed")
        self.assertEqual(len(self.paths), calls)
        self.assertFalse(self.stage.exists())
        self.assert_done(self.job.execute("retry"))

    def test_cancel_reclaims_owned_checkpoints_never_replaced_inode(self):
        self.setup_job()
        self.interrupt()
        self.assertTrue(self.stage.exists())
        self.stage.rename(self.root / "original")
        self.stage.write_bytes(b"not mine")
        self.stage.chmod(0o600)
        with self.assertRaisesRegex(InputProblem, "local_stage_conflict"):
            self.job.control("cancel")
        self.assertEqual(self.stage.read_bytes(), b"not mine")
        self.stage.unlink()
        (self.root / "original").rename(self.stage)
        self.assertEqual(self.job.control("cancel")["state"], "cancelled")
        self.assertFalse(self.note.exists())
        self.assertFalse(self.stage.exists())

    def test_cancel_during_segmented_worker_cleans_owned_parts(self):
        self.setup_job()
        self.assertEqual(self.interrupt("cancel")["state"], "cancelled")
        self.assertFalse(self.note.exists())
        self.assertFalse(self.stage.exists())

    def test_parallel_blocks_committed_in_order_with_if_match(self):
        self.setup_job(connections=3)
        other = threading.Event()

        def delays(url, start, body, headers):
            if start == CHUNK:
                self.assertTrue(other.wait(4))
            elif start == CHUNK * 2:
                other.set()
            return Response(body, 206, headers)

        self.transform = delays
        self.assert_done(self.job.execute("run"))
        self.assertEqual(self.paths[0][2], None)
        self.assertEqual(
            sorted(call[1][0] for call in self.paths), list(range(0, len(PAYLOAD), CHUNK))
        )
        self.assertTrue(all(call[2] == self.tag for call in self.paths[1:]))

    def test_unsafe_range_headers_never_publish(self):
        self.setup_job()
        for i, header in enumerate(
            [
                {"Content-Length": "2"},
                {"Content-Range": "bytes 1-2/3"},
                {"Content-Encoding": "gzip"},
                {"Transfer-Encoding": "chunked"},
            ]
        ):
            self.transform = lambda url, start, body, h: Response(body, 206, {**h, **header})
            result = self.job.execute("run" if not i else "retry")
            self.assertEqual(result["files"][0]["reason"], "invalid_range_response")
            self.assertFalse((self.dest / "file").exists())
        self.assertFalse(self.stage.exists())

    def test_no_strong_validator_uses_one_verified_stream(self):
        self.setup_job()
        self.tag = 'W/"weak"'
        self.assert_done(self.job.execute("run"))
        self.assertEqual([r[1] for r in self.paths], [(0, CHUNK - 1), None])

    def test_server_ignores_ranges_and_result_verified(self):
        self.setup_job()

        def reject(url, byte_range, tag):
            if byte_range:
                raise SourceHTTPStatus(Response(status=200))

        self.fault = reject
        self.assert_done(self.job.execute("run"))
        self.assertEqual(self.paths[-1][1], None)

    def test_transient_failure_restarts_only_at_last_committed_offset(self):
        self.setup_job(retries=1)

        def fail_once(url, byte_range, tag):
            if byte_range[0] == CHUNK and len(self.paths) == 2:
                raise TimeoutError

        self.fault = fail_once
        with patch.object(local_routes, "_wait") as wait:
            result = self.job.execute("run")
            wait.assert_called_once()
        self.assert_done(result)
        self.assertEqual([p[1][0] for p in self.paths[:3]], [0, CHUNK, CHUNK])
        self.assertEqual(result["files"][0]["transfer"]["attempts"], 2)

    def test_failed_automatic_route_uses_pinned_digest_and_mirror(self):
        self.setup_job(mirrors={"file": [BACKUP]}, retries=2)

        def fail(url, byte_range, tag):
            if url == PRIMARY:
                raise SourceHTTPStatus(Response(status=503))

        self.fault = fail
        with patch.object(local_routes, "_wait"):
            result = self.job.execute("run")
        self.assert_done(result)
        self.assertEqual(result["files"][0]["transfer"]["route"], "mirror-1")
        self.assertNotIn(BACKUP, str(result))
        self.assertTrue(all(call[0] == BACKUP for call in self.paths[1:]))
        self.assertNotIn("mirror.example.org", (self.job.meta / "source-history.json").read_text())

    def test_manual_route_never_switches_or_ignores_long_retry_after(self):
        self.setup_job(route="mirror-1", mirrors={"file": [BACKUP]}, retries=3)

        def hold(url, byte_range, tag):
            raise SourceHTTPStatus(Response(status=429, headers={"Retry-After": "120"}))

        self.fault = hold
        with patch.object(local_routes, "_wait") as wait:
            result = self.job.execute("run")
            wait.assert_not_called()
        self.assertEqual(result["state"], "failed")
        self.assertEqual([p[0] for p in self.paths], [BACKUP])

    def test_rank_accounts_for_current_speed_and_recent_history(self):
        self.setup_job()
        entry = dict(self.job.entries[0], size=10 * 1024**2)

        def probe(url, size, deadline):
            return 65536, (0.01 if url == BACKUP else 0.08)

        with patch.object(segments, "sample", side_effect=probe):
            order = local_routes._rank(self.job, entry, [PRIMARY, BACKUP], time.monotonic() + 4)
            self.assertEqual(order[0][1], BACKUP)
            local_jobs.save(
                self.job.meta / "source-history.json",
                {local_routes._key(PRIMARY): dict(at=int(time.time()), bps=100 * 1024**2)},
            )
            order = local_routes._rank(self.job, entry, [PRIMARY, BACKUP], time.monotonic() + 4)
            self.assertEqual(order[0][1], PRIMARY)

    def test_invalid_route_config_never_creates_job_or_probes(self):
        for change in (
            dict(connections=0),
            dict(chunk_bytes=100),
            dict(route="mirror-1"),
            dict(mirrors={"file": ["https://127.0.0.1/a"]}),
            dict(retries=6),
            dict(mirrors={"other": [BACKUP]}),
            dict(mirrors={"file": [PRIMARY]}),
        ):
            with self.assertRaises(InputProblem):
                self.setup_job(**change)
            self.assertFalse(self.dest.exists())
        self.assertEqual(self.paths, [])
