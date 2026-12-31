import tempfile
import unittest
import sys
import io
import hashlib
from pathlib import Path
from unittest.mock import patch, Mock
from scripts import ft_url as cli
import ft_public_worker as worker


class URLs(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.invalid/test.bin"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(cli, "A", self.root))
        self.enterContext(patch.object(worker, "ROOT", self.root))
        (self.root / "incoming").mkdir()
        (self.root / "deliveries").mkdir()
        self.sha = hashlib.sha256(b"abc").hexdigest()

    def test_syntax(self):
        for u in (
            "http://example.invalid/file",
            "https://localhost/file",
            "https://192.0.2.1/test",
            "https://user:invalid@example.invalid/file",
            "https://example.invalid/file?dummy=1",
            "https://example.invalid/file.html",
            "https://example.invalid:8123/file",
            "https://example.invalid/../..",
        ):
            with self.assertRaises(ValueError):
                worker.identity(u)

    def test_status(self):
        with patch.object(cli, "rpc") as rpc:
            self.assertEqual(cli.transfer(self.url, None, "status")["state"], "no-receipt")
            rpc.assert_not_called()

    def test_no_direct_rpc(self):
        with (
            patch.object(cli.subprocess, "run") as run,
            self.assertRaisesRegex(ValueError, "direct-disabled"),
        ):
            cli.rpc("direct", {})
        run.assert_not_called()

    def test_manifest(self):
        self.assertEqual(worker.checksum(self.sha + "  test.bin", "test.bin", False), self.sha)
        self.assertIsNone(worker.checksum(self.sha + "  other.bin", "test.bin", False))
        with self.assertRaises(ValueError):
            worker.checksum(self.sha + "  test.bin\n" + "a" * 64 + "  test.bin", "test.bin", False)

    def test_chunked(self):
        stream = io.BytesIO(b"abc")
        stream.getheader = lambda k, d=None: {"Transfer-Encoding": "chunked"}.get(k, d)
        with (
            patch.object(worker, "open_public", return_value=(stream, Mock(), 0)),
            patch.object(worker, "published", return_value=None),
            patch.object(worker.shutil, "disk_usage", return_value=Mock(free=20 * 1024**3)),
        ):
            rec = worker.read_source(self.url, self.root, None, True)
        self.assertEqual(rec[1], self.sha)
        self.assertEqual(rec[0], 3)
        self.assertIsNone(rec[2])

    def test_hash_stop(self):
        stream = io.BytesIO(b"abc")
        stream.getheader = lambda k, d=None: {"Content-Length": "3"}.get(k, d)
        with (
            patch.object(worker, "open_public", return_value=(stream, Mock(), 0)),
            patch.object(worker.shutil, "disk_usage", return_value=Mock(free=20 * 1024**3)),
        ):
            with self.assertRaisesRegex(ValueError, "hash-mismatch"):
                worker.read_source(self.url, self.root, "0" * 64, True)
        self.assertFalse(list((self.root / "deliveries").iterdir()))

    def test_replay_and_conflict(self):
        n = worker.identity(self.url)
        worker.save(
            self.root / (n + ".json"),
            dict(
                n=n,
                url=self.url,
                expected=self.sha,
                history=[],
                event="complete",
                route="direct",
                record=dict(url=self.url, sha256=self.sha, size=3, verification="provided"),
            ),
        )
        with (
            patch.object(cli, "rpc") as rpc,
            patch.object(cli, "inspect_delivery", return_value=dict(state="verified")),
        ):
            for _ in range(2):
                self.assertEqual(cli.transfer(self.url, None, "auto")["state"], "complete")
            with self.assertRaisesRegex(ValueError, "checksum-conflict"):
                cli.transfer(self.url, "0" * 64, "auto")
            rpc.assert_not_called()

    def test_403(self):
        mod = Mock()
        mod.client.return_value = (Mock(), "bucket")
        with (
            patch.dict(sys.modules, {"ft206_relay": mod}),
            patch("ft_dynamic.B", self.root),
            patch("ft_dynamic.Budget"),
            patch.object(cli, "rpc", return_value=dict(error="source_access_denied")) as rpc,
        ):
            with self.assertRaisesRegex(ValueError, "source_access_denied"):
                cli.transfer(self.url, None, "auto")
            self.assertEqual([c.args[0] for c in rpc.call_args_list], ["window"])

    def test_cap_destination(self):
        with self.assertRaisesRegex(ValueError, "destination"):
            worker.put(
                "https://"
                + "a" * 32
                + ".r2.cloudflarestorage.com/b/ft206-validation/"
                + "a" * 32
                + ".bin",
                "a" * 32,
                None,
                0,
            )
