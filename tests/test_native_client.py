"""Check the frozen entry point and, with --client, an explicitly selected ELF."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BINARY = None
PREVIOUS = None


class Entrypoint(unittest.TestCase):
    def test_only_expected_actions_and_inherited_anonymous_writer(self):
        from fast_transfer import local_control

        worker = runpy.run_path(str(ROOT / "scripts/native-entry.py"))["worker"]
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        args = ["/synthetic", "a" * 64, "run", str(writer)]
        with patch.object(local_control, "worker") as dispatch, tempfile.TemporaryFile() as regular:
            for invalid in (
                [], args[:-1], [".", *args[1:]], [args[0], "short", *args[2:]],
                [*args[:2], "cancel", str(writer)],
                *([*args[:-1], str(fd)] for fd in (0, 1, 2, -1, reader, regular.fileno(), 9999999999)),
            ):
                self.assertEqual(worker(invalid), 2)
            dispatch.assert_not_called()
            for action in ("run", "resume", "retry"):
                self.assertEqual(worker([*args[:2], action, str(writer)]), 0)
                dispatch.assert_called_with(*args[:2], action, writer)

    def test_builder_refuses_existing_target_before_loading_dependencies(self):
        build = runpy.run_path(str(ROOT / "scripts/build-native-client.py"))["build"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ft"
            path.write_bytes(b"existing")
            with self.assertRaisesRegex(SystemExit, "existing file"):
                build(path)
            self.assertEqual(path.read_bytes(), b"existing")


class Artifact(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.temp = self.root / "runtime"
        self.temp.mkdir(mode=0o700)
        self.job = self.root / "batch"
        self.env = dict(
            HOME=temp.name, XDG_STATE_HOME=str(self.root / "state"),
            TMPDIR=str(self.temp), LANG="C.UTF-8", PATH=str(self.root / "no-python"), TERM="dumb",
        )

    def invoke(self, *args, code=0, data=b"", pass_fds=()):
        result = subprocess.run(
            [BINARY, *args], cwd=self.root, env=self.env, timeout=30,
            input=data, capture_output=True, pass_fds=pass_fds,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b"")
        return result.stdout

    def local(self, *args):
        return json.loads(self.invoke("local", *args, "--json"))

    def submit(self, count=1):
        block = b"\0" * 1024**2
        digest = hashlib.sha256()
        for _ in range(count):
            digest.update(block)
        base = "https://example.invalid/"
        entry = dict(
            name="synthetic.bin", size=count * len(block), sha256=digest.hexdigest(),
            url=base + "file", source=dict(
                access="public", version="synthetic", record_url=base + "record",
                checksum_url=base + "digest", redistribution=dict(
                    status="reviewed", basis_url=base + "terms", note="Synthetic bytes"
                )
            ),
        )
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(dict(schema_version=1, files=[entry])))
        row = self.local("submit", manifest, "-o", self.job)
        self.assertEqual(row["state"], "ready")
        path = self.job / entry["name"]
        with path.open("xb") as stream:
            stream.truncate(entry["size"])
        path.chmod(0o600)
        return row["job_id"]

    def test_linux_elf_help_and_version_without_python_path(self):
        with BINARY.open("rb") as stream:
            elf = stream.read(20)
        self.assertEqual(elf[:6], b"\x7fELF\x02\x01")
        self.assertEqual(int.from_bytes(elf[18:20], "little"), 62)  # EM_X86_64
        version = json.loads(self.invoke("--version", "--json"))["version"]
        self.assertIn(version.encode(), self.invoke("--version"))
        self.assertIn(b"local", self.invoke("--help"))
        self.assertEqual(self.local("list")["jobs"], [])

    def test_background_handoff_and_independent_verification(self):
        job_id = self.submit(count=128)
        handle = "@" + job_id[:12]
        self.assertEqual(self.local("pause", handle)["state"], "paused")
        started = self.local("resume", handle, "--background")
        self.assertEqual((started["state"], started["background"]), ("started", True))
        # This is a new independent process, after the launcher exited.
        output = self.invoke("local", "status", handle, "--watch", "--interval", "1", "--json")
        result = json.loads(output.splitlines()[-1])
        self.assertEqual((result["state"], result["verified_bytes"]), ("complete", 128 * 1024**2))
        self.assertEqual(self.local("verify", handle)["state"], "complete")
        self.assertEqual(self.local("report", handle)["job_id"], job_id)
        self.assertIn(b"COMPLETE", self.invoke("local", "tui", "--once"))
        self.assertEqual(self.local("tui"), self.local("list"))
        deadline = time.monotonic() + 5
        while list(self.temp.glob("_MEI*")) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(list(self.temp.glob("_MEI*")))

    def test_internal_command_rejects_regular_file_and_invalid_action(self):
        job_id = self.submit()
        with tempfile.TemporaryFile(dir=self.root) as file:
            fd = file.fileno()
            self.invoke("__ft_worker", self.job, job_id, "run", str(fd), pass_fds=(fd,), code=2)
            self.assertEqual(os.fstat(fd).st_size, 0)
        self.invoke("__ft_worker", self.job, job_id, "invalid", "1", code=2)
        self.assertEqual(self.local("status", self.job)["state"], "ready")

    def test_read_only_mcp_stdio(self):
        job_id = self.submit()
        messages = [
            dict(id=1, method="initialize", params=dict(
                protocolVersion="2025-11-25", capabilities={}, clientInfo=dict(name="test", version="1")
            )),
            dict(method="notifications/initialized"),
            dict(id=2, method="tools/list"),
            dict(id=3, method="tools/call", params=dict(name="local_list", arguments={})),
        ]
        data = b"".join(json.dumps(dict(jsonrpc="2.0", **row)).encode() + b"\n" for row in messages)
        response = self.invoke("mcp", data=data)
        replies = [json.loads(line) for line in response.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["local_list", "local_status"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["jobs"][0]["job_id"], job_id)
        self.assertNotIn(b"synthetic.bin", response)

    def test_interactive_board_without_python(self):
        self.submit()
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 16, 56, 0, 0))
        try:
            proc = subprocess.Popen(
                [BINARY, "local", "tui"], cwd=self.root, env=dict(self.env, TERM="xterm-256color"),
                stdin=slave, stdout=slave, stderr=slave,
            )
        finally:
            os.close(slave)
        try:
            output = bytearray()
            deadline = time.monotonic() + 10
            while b"synthetic.bin" not in output:
                timeout = deadline - time.monotonic()
                if timeout <= 0 or not select.select([master], [], [], timeout)[0]:
                    self.fail(output[-500:])
                output.extend(os.read(master, 4096))
            os.write(master, b"q")
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_ssh_native_activation_and_cross_format_rollback(self):
        from test_deploy_client import ALIAS, DEPLOY, FAKE_SSH, digest

        tools = self.root / "remote-tools"
        home = self.root / "target"
        tools.mkdir()
        home.mkdir(mode=0o700)
        for tool in ("id stat flock mkdir od tr ln mv mktemp sha256sum chmod readlink "
                     "wc rm sync cat env uname").split():
            (tools / tool).symlink_to(shutil.which(tool, path=os.defpath))
        self.assertIsNone(shutil.which("python3", path=str(tools)))
        fake = self.root / "ssh"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_SSH)
        fake.chmod(0o700)
        active = home / ".fast-transfer-client/ft"
        expected = json.loads(self.invoke("--version", "--json"))["version"]

        def apply(package, version, *, rollback=False, python=False, code=0):
            env = dict(self.env, PATH=str(self.root), TARGET_HOME=str(home), MODE="ok",
                       LOG=str(self.root / "log"))
            if not python:
                env["TARGET_PATH"] = str(tools)
            action = ["--rollback"] if rollback else ["--client", package]
            proc = subprocess.run(
                [sys.executable, "-ISB", DEPLOY, "--host", ALIAS, *action, "--sha256",
                 digest(package), "--version", version, "--apply"],
                cwd=self.root, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
            if code == 0:
                self.assertEqual(digest(active), digest(package))
                self.assertEqual(active.stat().st_mode & 0o777, 0o500)
            return proc.stderr

        uname = tools / "uname"
        uname.unlink()
        uname.write_text("#!/bin/sh\nif [ \"$1\" = -m ]; then echo unsupported-arch; else echo Linux; fi\n")
        uname.chmod(0o700)
        self.assertIn("x86_64", apply(BINARY, expected, code=1))
        self.assertFalse(active.exists())
        uname.unlink()
        uname.symlink_to(shutil.which("uname", path=os.defpath))
        self.assertIn("version check failed", apply(BINARY, "999.0-test", code=1))
        self.assertFalse(active.exists())
        apply(BINARY, expected)
        if PREVIOUS:
            self.assertNotEqual(digest(BINARY), digest(PREVIOUS))
            previous = json.loads(subprocess.check_output(
                [PREVIOUS, "--version", "--json"], cwd=self.root, env=self.env, timeout=15
            ))["version"]
            apply(PREVIOUS, previous)
            apply(BINARY, expected, rollback=True)
            apply(PREVIOUS, previous, rollback=True)
        zipapp = self.root / "archive"
        subprocess.run(
            [sys.executable, "-ISB", ROOT / "scripts/build-client.py", "--output", zipapp],
            cwd=self.root, env=self.env, capture_output=True, check=True, timeout=15,
        )
        version = json.loads(subprocess.check_output(
            [sys.executable, "-ISB", zipapp, "--version", "--json"], env=self.env, timeout=15
        ))["version"]
        apply(zipapp, version, python=True)
        apply(BINARY, expected, rollback=True)
        self.assertIn("requires Python", apply(zipapp, version, rollback=True, code=1))
        self.assertEqual(digest(active), digest(BINARY))
        apply(zipapp, version, rollback=True, python=True)
        self.assertFalse(list(active.parent.glob(".stage-*")))

    def test_frozen_ssh_receiver_source_and_identical_file_skip(self):
        from test_local_ssh import FAKE

        job = "@" + self.submit()[:12]
        self.assertEqual(self.local("run", job)["state"], "complete")
        target = self.root / "target"
        target.mkdir(mode=0o700)
        log = self.root / "calls"
        fake = self.root / "ssh"
        fake.write_text(f"#!{sys.executable}\n" + FAKE)
        fake.chmod(0o700)
        self.env.update(PATH=str(self.root), MODE="ok", LOG=str(log), DEST=str(target))
        args = ["deliver", job, "--to", "ssh", "--host", "lab-transfer",
                "--directory", "research/group-A", "--json"]
        self.assertEqual(json.loads(self.invoke(*args))["status"], "planned")
        self.invoke(*args, "--apply", code=2)
        self.assertFalse(log.exists())
        for count in (0, 1):
            result = json.loads(self.invoke(*args, "--apply", "--yes"))
            self.assertEqual((result["status"], result["existing"]), ("verified", count))
        self.assertEqual((target / "research/group-A/synthetic.bin").read_bytes(), bytes(1024**2))
        self.assertEqual(len(log.read_text().splitlines()), 2)


def load_tests(loader, tests, pattern):
    """Do not auto-discover or execute random binaries from the checkout."""
    suite = loader.loadTestsFromTestCase(Entrypoint)
    if BINARY is not None:
        suite.addTests(loader.loadTestsFromTestCase(Artifact))
    return suite


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", required=True, type=Path, help="trusted, newly built executable")
    parser.add_argument("--previous-client", type=Path, help="another trusted ELF to test rollback")
    options = parser.parse_args()
    BINARY = options.client.resolve(strict=True)
    if options.previous_client:
        PREVIOUS = options.previous_client.resolve(strict=True)
    # The same kernel network denial applies to the bootloader and all workers.
    sys.modules["test_native_client"] = sys.modules[__name__]
    sys.argv = [sys.argv[0], "test_native_client"]
    runpy.run_path(str(ROOT / "tests/support/run_workflow_isolated.py"), run_name="__main__")
