"""Deterministic development archives using inert headers, never executing a candidate."""
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import runpy
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = runpy.run_path(str(ROOT / "scripts/bundle-client.py"))
REV = "abcd123" + "0" * 33


class ClientBundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.native = self.root / "unknown"
        self.notice = self.root / "notice"
        self.notice.write_bytes(b"synthetic license")
        (self.root / "PRIVATE").write_bytes(b"do not ship")
        self.header(62)

    def header(self, machine):
        header = b"\x7fELF\x02\x01\x01" + bytes(9) + bytes([3, 0, machine, 0])
        self.native.write_bytes(header)
        self.args = SimpleNamespace(native=self.native, sha256=hashlib.sha256(header).hexdigest(),
                                    python_license=self.notice, pyinstaller_license=self.notice)

    def test_archive_is_reproducible_and_contents_are_checked(self):
        meta, files = SCRIPT["collect"](self.args, REV)
        self.assertEqual(meta["arch"], "x86_64")
        self.assertEqual(json.loads(files["BUILD.json"]), meta)
        self.assertEqual(files["ft.pyz"], files["deploy/client/image/fast-transfer"])
        self.assertEqual(hashlib.sha256(files["ft.pyz"]).hexdigest(), meta["zipapp_sha256"])
        self.assertIn("scripts/install-client.sh", files)
        self.assertIn("scripts/deploy-client.py", files)
        self.assertIn("tests/support/check_client_compose.py", files)
        with zipfile.ZipFile(io.BytesIO(files["ft.pyz"])) as app:
            self.assertIn("fast_transfer/cli.py", app.namelist())
        self.assertNotIn("PRIVATE", files)
        one, two = self.root / "a.tar.gz", self.root / "b.tar.gz"
        sha = SCRIPT["pack"](one, meta, files)
        self.assertEqual(sha, SCRIPT["pack"](two, *SCRIPT["collect"](self.args, REV)))
        self.assertEqual(sha, hashlib.sha256(one.read_bytes()).hexdigest())
        self.assertEqual(one.read_bytes(), two.read_bytes())
        with tarfile.open(one) as tar:
            members = tar.getmembers()
            self.assertEqual(len(members), len(files))
            for item in members:
                self.assertTrue(item.isreg())
                self.assertEqual((item.uid, item.gid, item.mtime, item.mode & 0o077), (0, 0, 0, 0))
                prefix, name = item.name.split("/", 1)
                self.assertEqual(prefix, "fast-transfer-linux-x86_64-abcd123")
                self.assertNotIn("..", Path(name).parts)
                self.assertEqual(tar.extractfile(item).read(), files[name])
                if name in ("ft", "ft.pyz"):
                    self.assertEqual(item.mode, 0o700)
        checked = {name: sha for sha, name in (line.split("  ") for line in files["SHA256SUMS"].decode().splitlines())}
        self.assertEqual(checked, {key: hashlib.sha256(val).hexdigest() for key, val in files.items()
                                   if key != "SHA256SUMS"})

    def test_offline_docs_resolve_links_and_point_to_the_shipped_program(self):
        _, files = SCRIPT["collect"](self.args, REV)
        self.assertIn(f"/blob/{REV}/tests/".encode(), files["docs/local-ranges.md"])
        for name, data in files.items():
            if not name.endswith(".md"):
                continue
            self.assertNotIn(b"./dist/fast-transfer", data)
            for link in re.findall(r"\]\(([^)]+)\)", data.decode()):
                if not link.startswith(("https:", "http:", "#")):
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), link.split("#")[0]))
                    self.assertIn(target, files, f"{name} links to missing {target}")

    def test_arm64_does_not_replace_existing_output(self):
        self.header(183)
        meta, files = SCRIPT["collect"](self.args, REV)
        self.assertEqual(meta["arch"], "arm64")
        for target in (self.notice, self.root / "alias"):
            if target != self.notice:
                target.symlink_to(self.notice)
            with self.assertRaises(FileExistsError):
                SCRIPT["pack"](target, meta, files)
        self.assertEqual(self.notice.read_bytes(), b"synthetic license")

    def test_wrong_digest_architecture_and_non_regular_file_are_refused(self):
        self.args.sha256 = "0" * 64
        with self.assertRaisesRegex(ValueError, "mismatch"):
            SCRIPT["collect"](self.args, REV)
        self.header(40)
        with self.assertRaisesRegex(ValueError, "ARM64"):
            SCRIPT["collect"](self.args, REV)
        self.native.unlink()
        self.native.symlink_to(self.notice)
        with self.assertRaises(OSError):
            SCRIPT["collect"](self.args, REV)
        self.native.unlink()
        os.mkfifo(self.native)
        with self.assertRaisesRegex(ValueError, "regular file"):
            SCRIPT["collect"](self.args, REV)
