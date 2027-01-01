"""Kernel-offline deployment tests. PATH contains only our simulated ssh."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts/deploy-client.py"
ALIAS = "lab-transfer"
FAKE_SSH = """
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
Path(os.environ["LOG"]).write_text(json.dumps(args))
assert args[-3:-1] == ["--", "lab-transfer"]
mode = os.environ["MODE"]
if mode == "offline":
    print("PRIVATE address or path", file=sys.stderr)
    sys.exit(255)
if mode == "invalid-reply":
    print("PRIVATE unexpected login banner")
    sys.exit(0)
body = sys.stdin.buffer.read()
if mode == "tamper":
    body += b"changed"
env = {"PATH": os.environ.get("TARGET_PATH", os.path.dirname(sys.executable) + ":" + os.defpath),
       "HOME": os.environ["TARGET_HOME"]}
if mode == "old-python":
    env["PATH"] = os.environ["PATH"] + ":" + env["PATH"]
# Model the remote shell locally, without forwarding arguments through our shell.
proc = subprocess.run(["/bin/sh", "-c", args[-1]], input=body, env=env, cwd=env["HOME"])
sys.exit(proc.returncode)
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Deployment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = tempfile.TemporaryDirectory()
        cls.addClassCleanup(source.cleanup)
        cls.client = Path(source.name) / "client $(unexpected); name"
        subprocess.run(
            [sys.executable, "-ISB", ROOT / "scripts/build-client.py", "--output", cls.client],
            capture_output=True, check=True, timeout=10,
        )
        cls.version = json.loads(subprocess.check_output(
            [sys.executable, "-ISB", cls.client, "--version", "--json"], timeout=10
        ))["version"]
        cls.other = cls.client.with_name("second build")
        cls.other.write_bytes(cls.client.read_bytes())
        with zipfile.ZipFile(cls.other, "a") as archive:
            archive.comment = b"Distinct build of the same client version"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "student home; test"
        self.home.mkdir(mode=0o700)
        self.install = self.home / ".fast-transfer-client"
        self.entry = self.install / "ft"
        self.log = self.root / "ssh-log"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake = self.bin / "ssh"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_SSH)
        fake.chmod(0o700)

    def invoke(self, *args, code=0, mode="ok"):
        env = dict(PATH=str(self.bin), HOME=str(self.root), TARGET_HOME=str(self.home),
                   LOG=str(self.log), MODE=mode)
        result = subprocess.run(
            [sys.executable, "-ISB", DEPLOY, *args],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=15,
        )
        text = result.stdout + result.stderr
        self.assertEqual(result.returncode, code, text)
        self.assertNotIn("PRIVATE", text)
        self.assertNotIn("Traceback", text)
        return text

    def apply(self, client=None, *, version=None, rollback=False, **kwargs):
        client = client or self.client
        action = ["--rollback"] if rollback else ["--client", client]
        return self.invoke("--host", ALIAS, *action, "--sha256", digest(client),
                           "--version", version or self.version, "--apply", **kwargs)

    def test_preview_never_connects_or_executes_package(self):
        marker = self.root / "unexpected"
        artifact = self.root / "test"
        artifact.write_text(f"#!/usr/bin/env python3\nopen({str(marker)!r}, 'w').close()\n")
        text = self.invoke("--host", ALIAS, "--client", artifact)
        self.assertIn("Plan only", text)
        self.assertIn(digest(artifact), text)
        self.assertIn("Plan only", self.invoke("--host", ALIAS, "--rollback", "--sha256", "a" * 64))
        self.assertFalse(marker.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(self.install.exists())

    def test_companion_must_be_present_and_match_before_connecting(self):
        copy = self.root / "deploy-client.py"
        copy.write_bytes(DEPLOY.read_bytes())
        companion = copy.with_name("install-client.sh")
        original = DEPLOY.with_name("install-client.sh").read_bytes()
        for replacement in (None, b"", original.replace(b"ft_receive() {", b"ft_receive() { exit 0;")):
            if replacement is not None:
                companion.write_bytes(replacement)
            result = subprocess.run(
                [sys.executable, "-ISB", copy, "--host", ALIAS, "--client", self.client,
                 "--sha256", digest(self.client), "--version", self.version, "--apply"],
                cwd=self.root, env=dict(PATH=str(self.bin), HOME=str(self.root),LOG=str(self.log)),
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("install-client.sh", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(self.log.exists())

    def test_bad_inputs_rejected_before_ssh(self):
        for host in ("-oProxyCommand=bad", "lab;echo", "lab\n", "u@host", "192.0.2.1", "host.example"):
            with self.subTest(host=host):
                self.invoke("--host", host, "--client", self.client, "--apply",
                            "--version", self.version, "--sha256", digest(self.client), code=2)
        for extra in ([], ["--sha256", "0" * 64], ["--version", self.version],
                      ["--sha256", "a", "--version", self.version],
                      ["--sha256", digest(self.client), "--version", "1;echo"],
                      ["--sha256", "0" * 64, "--version", self.version]):
            self.invoke("--host", ALIAS, "--client", self.client, "--apply", *extra, code=2)
        self.invoke("--host", ALIAS, "--client", self.client, "--sha256", digest(self.client),
                    "--version", self.version, "--app", code=2)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.install.exists())

    def test_recognizes_linux_elf_architectures_in_preview_without_running_them(self):
        artifact=self.root / "foreign"
        for name, machine in (("x86_64",62),("ARM64",183)):
            for kind in (2,3):
                artifact.write_bytes(b"\x7fELF\x02\x01\x01"+bytes(9)+bytes([kind,0,machine,0]))
                self.assertIn(name,self.invoke("--host",ALIAS,"--client",artifact))
        self.assertFalse(self.log.exists())

    def test_rejects_incompatible_elf_before_ssh(self):
        artifact = self.root / "unsupported"
        for header in (
            b"\x7fELF", b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x28\x00",
            b"\x7fELF\x01\x01\x01" + bytes(9) + b"\x02\x00>\x00",
        ):
            artifact.write_bytes(header)
            self.assertIn("x86_64 or ARM64", self.apply(artifact, code=2))
        self.assertFalse(self.log.exists())

    def test_install_repeat_upgrade_and_explicit_rollback(self):
        preserved = [self.home / name for name in (
            ".local/bin/fast-transfer", ".local/state/fast-transfer/local-jobs/job.json",
            "batch/.ft/state.json", ".profile",
        )]
        for path in preserved:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"untouched")
        self.assertIn("Install verified", self.apply())
        argv = json.loads(self.log.read_text())
        for item in ("-T", "StrictHostKeyChecking=yes", "BatchMode=yes", "ClearAllForwardings=yes",
                     "ForwardAgent=no", "UpdateHostKeys=no", "ControlPath=none"):
            self.assertIn(item, argv)
        self.assertNotIn(str(self.client), argv[-1])
        self.assertNotIn(digest(self.client), argv[-1])
        self.assertEqual(stat.S_IMODE(self.install.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o500)
        self.assertEqual(digest(self.entry), digest(self.client))
        first = self.entry.resolve()
        inode = self.entry.lstat().st_ino
        self.apply()
        self.assertEqual(self.entry.lstat().st_ino, inode)
        self.assertIn("Previous SHA-256  " + digest(self.client), self.apply(self.other))
        second = self.entry.resolve()
        self.assertEqual(digest(second), digest(self.other))
        self.assertNotEqual(first, second)
        self.assertIn("Rollback verified", self.apply(rollback=True))
        self.assertEqual(self.entry.resolve(), first)
        self.assertEqual(digest(second), digest(self.other))
        self.assertFalse(list(self.install.glob(".stage-*")))
        self.assertTrue(all(path.read_bytes() == b"untouched" for path in preserved))

    def test_hash_or_version_failure_keeps_current_entry(self):
        self.apply()
        entry = self.entry.readlink()
        self.assertIn("SHA-256 mismatch", self.apply(self.other, mode="tamper", code=1))
        self.assertIn("version check failed", self.apply(self.other, version="999.0-test", code=1))
        self.assertEqual(self.entry.readlink(), entry)
        self.assertFalse((self.install / ("ft-" + digest(self.other))).exists())
        self.assertFalse(list(self.install.glob(".stage-*")))

    def test_zipapp_requires_supported_python_before_activation(self):
        self.apply()
        probe = self.bin / "python3"
        probe.write_text("#!/bin/sh\nexit 1\n")
        probe.chmod(0o700)
        self.assertIn("Python 3.10", self.apply(self.other, mode="old-python", code=1))
        self.assertEqual(digest(self.entry), digest(self.client))
        self.assertFalse((self.install / ("ft-" + digest(self.other))).exists())

    def test_package_modified_during_version_probe_is_not_activated(self):
        self.apply()
        changed = self.root / "self-modifying-test-client"
        changed.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "path = Path(__file__)\n"
            "path.chmod(0o700)\n"
            "path.write_bytes(b'changed')\n"
            "path.chmod(0o500)\n"
            f"print({json.dumps(dict(version=self.version))!r})\n"
        )
        self.assertIn("SHA-256 mismatch", self.apply(changed, code=1))
        self.assertEqual(digest(self.entry), digest(self.client))
        self.assertFalse((self.install / ("ft-" + digest(changed))).exists())

    def test_symlink_at_retained_name_never_runs_or_replaces_it(self):
        self.apply()
        release = self.install / ("ft-" + digest(self.other))
        release.symlink_to(self.other)
        self.assertIn("Unsafe or unrelated", self.apply(self.other, code=1))
        self.assertEqual(release.readlink(), self.other)
        self.assertEqual(digest(self.entry), digest(self.client))

    def test_missing_or_tampered_rollback_never_switches(self):
        self.assertIn("No retained package", self.apply(rollback=True, code=1))
        self.assertFalse(self.install.exists())
        self.apply()
        old = self.entry.resolve()
        self.apply(self.other)
        old.chmod(0o700)
        old.write_bytes(b"changed")
        old.chmod(0o500)
        self.assertIn("SHA-256 mismatch", self.apply(rollback=True, code=1))
        self.assertEqual(digest(self.entry), digest(self.other))

    def test_unrelated_installation_and_symlink_are_never_overwritten(self):
        self.install.mkdir(mode=0o700)
        self.entry.write_bytes(b"existing installation")
        self.assertIn("Unsafe or unrelated", self.apply(code=1))
        self.assertEqual(self.entry.read_bytes(), b"existing installation")
        self.install.rename(self.home / "other")
        self.install.symlink_to("other")
        self.assertIn("Unsafe or unrelated", self.apply(code=1))
        self.assertEqual(self.entry.read_bytes(), b"existing installation")

    def test_lock_and_foreign_entry_block_activation(self):
        self.apply()
        fd = os.open(self.install, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("lock", self.apply(self.other, code=1))
        finally:
            os.close(fd)
        self.assertEqual(digest(self.entry), digest(self.client))
        self.entry.unlink()
        self.entry.symlink_to("../elsewhere")
        self.assertIn("Unsafe or unrelated", self.apply(self.other, code=1))
        self.assertEqual(str(self.entry.readlink()), "../elsewhere")
        self.assertFalse((self.home / "elsewhere").exists())

    def test_unverified_replies_are_not_success(self):
        for mode in ("offline", "invalid-reply"):
            self.assertIn("No verified reply", self.apply(mode=mode, code=1))
        self.assertFalse(self.install.exists())
