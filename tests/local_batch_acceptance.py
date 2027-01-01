"""Opt-in local load test. Run via tests/support/run_workflow_isolated.py local_batch_acceptance."""

import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer.local_jobs import Job, submit
from test_safe_download import Response


class LocalBatch(unittest.TestCase):
    def test_thousand_files_five_failures(self):
        total = 1000
        payload = b"test output\n"
        record = "https://example.org/snapshot"
        source = dict(
            access="public",
            version="test",
            record_url=record,
            checksum_url=record,
            redistribution=dict(status="reviewed", note="synthetic", basis_url=record),
        )
        files = [
            dict(
                name=f"f{i}.txt",
                url=f"{record}/{i}",
                size=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                source=source,
            )
            for i in range(total)
        ]
        failures = {0, 16, 539, 998, 999}
        calls = []

        def respond(url, *args):
            index = int(url.rsplit("/", 1)[-1])
            calls.append(index)
            failed = index in failures and calls.count(index) == 1
            return Response(b"x" * len(payload) if failed else payload), MagicMock(), 0

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("fast_transfer.download.open_public", side_effect=respond),
            patch(
                "fast_transfer.space.shutil.disk_usage",
                return_value=MagicMock(free=20 * 1024**3),
            ),
        ):
            dest = Path(tmp) / "batch"
            path = Path(tmp) / "input.json"
            path.write_text(json.dumps(dict(schema_version=1, files=files)))
            submit(dest, path, 1024, 30)
            for action, count, expected_calls in (
                ("run", 995, total),
                ("retry", total, 5),
                ("retry", total, 0),
            ):
                before, start = len(calls), time.monotonic()
                result = Job(dest).execute(action)
                print(
                    json.dumps(
                        dict(
                            action=action,
                            verified=result["completed"],
                            failed=result["failed"],
                            requests=len(calls) - before,
                            seconds=round(time.monotonic() - start, 3),
                        )
                    ),
                    flush=True,
                )
                self.assertEqual(result["completed"], count)
                self.assertEqual(result["failed"], total - count)
                self.assertEqual(len(calls) - before, expected_calls)
                self.assertEqual(result["verified_bytes"], count * len(payload))
            self.assertEqual(calls[total:], sorted(failures))
            self.assertEqual(
                [e.read_bytes() for e in dest.glob("*.txt")], [payload] * total
            )
            self.assertFalse(list((dest / ".ft/parts").iterdir()))
