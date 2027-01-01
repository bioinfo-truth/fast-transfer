"""Offline local installer checks. Only --client selects a real native program."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipapp


ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install-client.sh"
CLIENT = PREVIOUS = None


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "student home; test"
        self.home.mkdir(mode=0o700)
        self.install = self.home / ".fast-transfer-client"
        self.active = self.install / "ft"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in ("id stat flock mkdir od tr ln mv mktemp sha256sum chmod readlink "
                     "wc rm sync cat env uname").split():
            (self.tools / name).symlink_to(shutil.which(name, path=os.defpath))
        self.env = dict(PATH=str(self.tools), HOME=str(self.home), TMPDIR=tmp.name,
                        XDG_STATE_HOME=str(self.home / "state"), LANG="C.UTF-8")

    def invoke(self, *args, code=0):
        proc = subprocess.run(["/bin/sh", INSTALL, *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=30)
        text = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, code, text)
        self.assertNotIn("PRIVATE", text)
        self.assertFalse(list(self.install.glob(".stage-*")))
        return text

    def apply(self, path, version, *, rollback=False, code=0):
        mode = ["--rollback"] if rollback else ["--client", path]
        return self.invoke(*mode, "--apply", "--version", version, "--sha256", sha(path), code=code)


class Local(Sandbox):
    def setUp(self):
        super().setUp()
        self.python = self.tools / "python3"
        self.python.symlink_to(sys.executable)
        self.first = self.package("1.0")
        self.second = self.package("2.0-dev")

    def package(self, version, extra=""):
        src = self.root / version
        src.mkdir()
        (src / "__main__.py").write_text(
            "import json, sys\nassert sys.argv[1:] == ['--version', '--json']\n"
            + extra + f"print(json.dumps(dict(version={version!r})))\n"
        )
        path = self.root / f"client $(PRIVATE); {version}"
        zipapp.create_archive(src, path, interpreter="/usr/bin/env python3")
        path.chmod(0o600)
        return path

    def test_plan_does_not_execute_and_activation_requires_exact_consent(self):
        marker = self.root / "unexpected"
        client = self.package("9", f"open({str(marker)!r}, 'w').close()\n")
        plan = self.invoke("--client", client)
        self.assertIn("Plan only", plan)
        self.assertIn("Python zipapp", plan)
        self.assertIn(sha(client), plan)
        self.assertIn("Plan only", self.invoke("--rollback", "--sha256", sha(client)))
        for extra in (
            [], ["--sha256", sha(client)], ["--version", "9"],
            ["--version", "9", "--sha256", sha(client)[:8]],
            ["--version", "9", "--sha256", "0" * 64],
            ["--version", "9; PRIVATE", "--sha256", sha(client)],
            ["--version", "9", "--sha256", sha(client), "--rollback"],
            ["--version", "9", "--sha256", sha(client), "--apply"],
        ):
            self.invoke("--client", client, "--apply", *extra, code=1)
        self.invoke("--rollback", "--apply", code=1)
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_preview_refuses_wrong_package_and_unsupported_native_architecture(self):
        package = self.root / "other"
        other = 62 if os.uname().machine == "aarch64" else 183
        for body in (b"plain text", b"\x7fELF\x02\x01\x01" + bytes(9) + bytes([3,0,other,0]) + bytes(3)):
            package.write_bytes(body)
            self.assertIn("x86_64", self.invoke("--client", package, code=1))
            self.apply(package, "1.0", code=1)
        self.assertFalse(self.install.exists())

    def test_local_and_stdin_installations_share_retained_packages_and_entry(self):
        profile = self.home / ".profile"
        profile.write_text("untouched")
        self.apply(self.first, "1.0")
        self.assertEqual(self.install.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o500)
        first = self.active.readlink()
        self.assertEqual(str(first), "ft-" + sha(self.first))
        inode = self.active.lstat().st_ino
        self.apply(self.first, "1.0")
        self.assertEqual(self.active.lstat().st_ino, inode)

        # Exercise the exact remote wire format in a local shell. No SSH.
        source = INSTALL.read_text()
        body = source.split("# BEGIN FT RECEIVER\n")[1].split("# END FT RECEIVER\n")[0]
        header = f"install\n{sha(self.second)}\n2.0-dev\n".encode()
        reply = subprocess.check_output(
            ["/bin/sh", "-c", body + "\nft_receive"], input=header + self.second.read_bytes(),
            cwd=self.root, env=self.env, timeout=10,
        )
        self.assertEqual(json.loads(reply)["previous"], sha(self.first))
        self.assertEqual(sha(self.active), sha(self.second))
        self.assertIn(sha(self.second), self.apply(self.first, "1.0", rollback=True))
        self.assertEqual(self.active.readlink(), first)
        self.assertEqual(profile.read_text(), "untouched")
        self.assertEqual(set(self.home.iterdir()), {self.install, profile})

    def test_corrupt_missing_or_incompatible_package_never_activates(self):
        self.assertIn("No retained", self.apply(self.first, "1.0", rollback=True, code=1))
        self.assertFalse(self.install.exists())
        self.apply(self.first, "1.0")
        previous = self.active.resolve()
        self.assertIn("version check failed", self.apply(self.second, "99", code=1))
        self.assertEqual(self.active.resolve(), previous)
        self.apply(self.second, "2.0-dev")
        self.python.unlink()
        self.assertIn("Python 3.10", self.apply(self.first, "1.0", rollback=True, code=1))
        previous.chmod(0o700)
        previous.write_bytes(b"changed")
        previous.chmod(0o500)
        self.assertIn("mismatch", self.apply(self.first, "1.0", rollback=True, code=1))
        self.assertEqual(sha(self.active), sha(self.second))

    def test_conflicts_and_non_regular_sources_are_refused(self):
        link = self.root / "link"
        link.symlink_to(self.first)
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        for source in (link, fifo, self.home):
            self.invoke("--client", source, code=1)
        self.home.chmod(0o770)
        self.apply(self.first, "1.0", code=1)
        self.assertFalse(self.install.exists())
        self.home.chmod(0o700)
        alias = self.root / "alias"
        alias.symlink_to(self.home)
        self.env["HOME"] = str(alias) + "/"
        self.assertIn("Unsafe HOME", self.apply(self.first, "1.0", code=1))
        self.assertFalse(self.install.exists())
        self.env["HOME"] = str(self.home)
        self.install.mkdir(mode=0o700)
        self.active.write_bytes(b"another program")
        self.apply(self.first, "1.0", code=1)
        self.assertEqual(self.active.read_bytes(), b"another program")

    def test_busy_installation_stays_intact(self):
        self.apply(self.first, "1.0")
        fd = os.open(self.install, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("lock", self.apply(self.second, "2.0-dev", code=1))
        finally:
            os.close(fd)
        self.assertEqual(sha(self.active), sha(self.first))


class Native(Sandbox):
    def test_real_package_with_no_python_preserves_the_practice_job(self):
        self.assertIsNone(shutil.which("python3", path=self.env["PATH"]))

        def run(tool, *args):
            return json.loads(subprocess.check_output(
                [tool, *args, "--json"], cwd=self.root, env=self.env, timeout=30
            ))

        version = run(CLIENT, "--version")["version"]
        package = self.root / "ft"
        shutil.copyfile(CLIENT, package)
        package.chmod(0o600)
        self.assertIn(f"Linux {os.uname().machine} native", self.invoke("--client", package))
        self.assertFalse(self.install.exists())
        self.assertIn("version check failed", self.apply(package, "999.0-test", code=1))
        self.assertFalse(self.active.exists())
        self.apply(package, version)
        self.assertEqual(sha(self.active), sha(CLIENT))
        job = run(self.active, "demo", "--local", "-o", "practice")
        handle = "@" + job["job_id"][:12]
        run(self.active, "label", handle, "练习样本 A")
        if PREVIOUS:
            self.assertNotEqual(sha(PREVIOUS), sha(CLIENT))
            self.apply(PREVIOUS, run(PREVIOUS, "--version")["version"])
            self.assertEqual(sha(self.active), sha(PREVIOUS))
        self.apply(package, version, rollback=True)
        self.assertEqual(sha(self.active), sha(CLIENT))
        self.assertEqual(run(self.active, "jobs")["jobs"][0]["label"], "练习样本 A")
        self.assertEqual(run(self.active, "verify", handle)["state"], "complete")


def load_tests(loader, tests, pattern):
    suite = loader.loadTestsFromTestCase(Local)
    if CLIENT is not None:
        suite.addTests(loader.loadTestsFromTestCase(Native))
    return suite


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--previous-client", type=Path)
    args = parser.parse_args()
    CLIENT = args.client.resolve(strict=True)
    if args.previous_client:
        PREVIOUS = args.previous_client.resolve(strict=True)
    sys.modules["test_install_client"] = sys.modules[__name__]
    sys.argv = [sys.argv[0], "test_install_client"]
    runpy.run_path(str(ROOT / "tests/support/run_workflow_isolated.py"), run_name="__main__")
