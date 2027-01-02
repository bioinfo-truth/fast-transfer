"""The controller writes atomic journals. The observer never runs transfers."""

import contextlib
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import ft_watch
import test_ft_account as shared


class Watch(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        url = "https://example.org/private-name"
        self.job = shared.identity(url)
        self.path = self.base / (self.job + ".json")
        self.row = dict(
            n=self.job, url=url, route="r2", event="window-plan", pos=0, meta={"size": 27}
        )
        self.clock = 0
        self.enterContext(patch.object(ft_watch.time, "monotonic", side_effect=lambda: self.clock))

    def write(self, **values):
        self.row.update(values)
        shared.cli.save(self.path, self.row)

    def run_cli(self, callback):
        output = io.StringIO()

        def sleep(seconds):
            self.assertEqual(output.getvalue(), "")
            self.clock += seconds
            self.assertLessEqual(self.clock, 30)
            callback()

        with (
            patch.object(ft_watch.time, "sleep", side_effect=sleep),
            contextlib.redirect_stdout(output),
        ):
            code = ft_watch.main(
                [self.job, "--state-dir", str(self.base), "--interval", "3", "--stall-after", "5"]
            )
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return code, json.loads(output.getvalue())

    def test_future_journal_and_silent_progress_require_final_receipt(self):
        receipt = dict(url=self.row["url"], size=27, sha256="a" * 64)
        events = iter(
            [
                dict(event="parts-requested", window=dict(seen={"1": "tag"})),
                dict(event="window-closed", window={}, pos=27),
                dict(event="received", record=receipt),
                dict(event="complete"),
            ]
        )
        result = self.run_cli(lambda: self.write(**next(events)))
        self.assertEqual(result, (0, {"status": "complete", "verified_bytes": 27}))
        self.assertEqual(self.clock, 12)

    def test_rewrites_and_retries_do_not_hide_stall(self):
        self.write(pos=7)
        result = self.run_cli(
            lambda: self.write(event="source-backoff", retry={"attempt": self.clock})
        )
        self.assertEqual(result, (3, {"status": "stalled", "verified_bytes": 7}))
        self.assertEqual(self.clock, 5)

    def test_failure_is_terminal_and_redacted(self):
        self.write(failure=dict(reason="do-not-print"))
        original = self.path.read_bytes()
        self.assertEqual(self.run_cli(self.fail), (1, {"status": "failed", "verified_bytes": 0}))
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_receipt_or_changed_order_never_succeeds(self):
        for change in (dict(event="complete"), dict(n="0" * 32), dict(approval=["x", "y", "z"])):
            shared.cli.save(self.path, dict(self.row, **change))
            self.assertEqual(self.run_cli(self.fail), (2, {"status": "unavailable"}))
        self.write()
        self.assertEqual(self.run_cli(self.path.unlink), (2, {"status": "unavailable"}))

    def test_claim_must_match_real_completed_controller_record_without_contacting_delivery(self):
        env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.register()
        receipt = env.submit(env.first)
        job = shared.identity(env.first)
        claim = list(env.claim[env.first])
        with (
            patch.object(shared.cli, "inspect_delivery") as remote,
            patch.object(shared.cli, "rpc") as rpc,
        ):
            self.assertEqual(ft_watch.watch(env.root, job)[0], 2)
            self.assertEqual(
                ft_watch.watch(env.root, job, claim),
                (0, dict(status="complete", verified_bytes=receipt["size"])),
            )
            remote.assert_not_called()
            rpc.assert_not_called()
