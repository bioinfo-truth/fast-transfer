import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch
from scripts import ft_relay_status as relay


class Readback(unittest.TestCase):
    def setUp(self):
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = dict(url="https://example.invalid/data.txt", size=1, sha256="a" * 64)
        self.cat = {"x": self.source}
        self.f = self.d / "test.json"
        self.probe = self.enterContext(
            patch.object(relay, "inspect_delivery", return_value={"state": "verified"})
        )

    def check(self, *steps):
        self.f.write_text(
            json.dumps(
                dict(
                    n="a" * 32,
                    source=self.source,
                    events=[dict(event=k) for k in steps],
                )
            )
        )
        return relay.status(self.d, "test", self.cat)["state"]

    def test_no_receipt(self):
        self.assertEqual(relay.status(self.d, "test", self.cat)["state"], "no-receipt")
        self.assertEqual(list(self.d.iterdir()), [])
        self.probe.assert_not_called()

    def test_partial(self):
        self.assertEqual(
            self.check("put-start", "target-verified", "bridge-start", "bridge-interrupted"),
            "incomplete",
        )
        self.assertEqual(self.probe.call_count, 1)

    def test_incomplete_claim(self):
        self.assertEqual(self.check("put-start", "target-verified", "complete"), "inconsistent")

    def test_both_required(self):
        events = [
            "put-start",
            "target-verified",
            "bridge-start",
            "committed",
            "bd-verified",
            "bd-absent",
            "complete",
        ]
        self.probe.side_effect = [dict(state="verified"), dict(state="mismatch")]
        self.assertEqual(self.check(*events), "verification-failed")

    def test_inflight(self):
        def changed(*args):
            self.f.write_text("{}")
            return dict(state="verified")

        self.probe.side_effect = changed
        self.assertEqual(self.check("put-start", "target-verified"), "changed-during-check")

    def test_bad_label(self):
        with self.assertRaises(ValueError):
            relay.status(self.d, "../test", self.cat)
