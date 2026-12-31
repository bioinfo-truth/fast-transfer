"""Reject invalid Task archive members before running any packaged code."""

import hashlib
import io
import json
from pathlib import Path
import runpy
import tarfile
import tempfile
import unittest

release = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check-m1-release.py"))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "runtime.tar.gz"
        self.name = "fast_transfer/task.py"
        self.content = b"# fixture\n"
        self.expected = {
            self.name: hashlib.sha256(self.content).hexdigest(),
            "release.json": None,
        }

    def unpack(
        self,
        *,
        revision="rev",
        data=None,
        name=None,
        mode=0o600,
        kind=tarfile.REGTYPE,
        duplicate=False,
        omit=False,
    ):
        manifest = {
            "schema": "fast-transfer-release-v1",
            "revision": revision,
            "sdk_commit": "pinned",
            "architecture": "linux-amd64",
            "files": {self.name: {"mode": 0o600, "sha256": self.expected[self.name]}},
        }
        with tarfile.open(self.path, "w:gz") as archive:
            if not omit:
                item = tarfile.TarInfo(name or self.name)
                item.mode = mode
                item.type = kind
                payload = data or self.content
                if kind == tarfile.REGTYPE:
                    item.size = len(payload)
                else:
                    item.linkname = "release.json"
                for _ in range(2 if duplicate else 1):
                    archive.addfile(item, io.BytesIO(payload))
            info = tarfile.TarInfo("release.json")
            info.mode = 0o600
            blob = json.dumps(manifest).encode()
            info.size = len(blob)
            archive.addfile(info, io.BytesIO(blob))
        stage = self.root / "unpacked"
        return release["unpack_task"](self.path, stage, "rev", "pinned", self.expected)

    def test_valid_members(self):
        self.assertEqual(self.unpack(), release["digest"](self.root / "unpacked/release.json"))

    def test_wrong_revision(self):
        with self.assertRaisesRegex(SystemExit, "manifest mismatch"):
            self.unpack(revision="different")

    def test_missing_member(self):
        with self.assertRaisesRegex(SystemExit, "incomplete Task"):
            self.unpack(omit=True)

    def test_wrong_content(self):
        with self.assertRaisesRegex(SystemExit, "input mismatch"):
            self.unpack(data=b"replaced")

    def test_unexpected_name(self):
        with self.assertRaisesRegex(SystemExit, "invalid Task archive member"):
            self.unpack(name="../outside")
        self.assertFalse((self.root / "outside").exists())

    def test_link(self):
        with self.assertRaisesRegex(SystemExit, "invalid Task archive member"):
            self.unpack(kind=tarfile.SYMTYPE)

    def test_duplicate_member(self):
        with self.assertRaisesRegex(SystemExit, "invalid Task archive member"):
            self.unpack(duplicate=True)

    def test_excess_permissions(self):
        with self.assertRaisesRegex(SystemExit, "invalid Task archive member"):
            self.unpack(mode=0o644)
