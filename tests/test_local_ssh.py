"""Local protocol tests. Only the fake SSH binary is present on the sender's PATH."""

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from fast_transfer import local_ssh
from fast_transfer.intake import InputProblem


ROOT = Path(__file__).resolve().parents[1]
HOST, DIRECTORY = "lab-transfer", "research/group-A"
FAKE = r"""
import json, os, shlex, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
assert args[-3:-1] == ["--", "lab-transfer"]
env = dict(PATH=os.path.dirname(sys.executable) + ":" + os.defpath, HOME=os.environ["DEST"])
command = args[-1]
mode = os.environ["MODE"]
if mode == "offline":
    print("PRIVATE server detail", file=sys.stderr)
    sys.exit(255)
if mode == "corrupt-final":
    # Change one byte *after* link(2). Only an independent final read can detect it.
    parts = shlex.split(command)
    parts[-1] = '''
import os
link = os.link
def fault(src, dst, **kw):
    link(src, dst, **kw)
    fd = os.open(dst, os.O_WRONLY, dir_fd=kw["dst_dir_fd"])
    os.write(fd, b"!")
    os.close(fd)
os.link = fault
''' + parts[-1]
    command = shlex.join(parts)

child = subprocess.Popen(["/bin/sh", "-c", command], stdout=subprocess.PIPE, cwd=env["HOME"], env=env)
first = child.stdout.readline()
if first == b"READY\n" and mode == "moved":
    folder = Path(env["HOME"]) / "research/group-A"
    folder.rename(folder.parent / "moved")
    folder.mkdir(mode=0o700)
if first == b"READY\n" and mode == "race":
    target = Path(env["HOME"]) / "research/group-A/synthetic.txt"
    target.write_bytes(b"another writer")
    target.chmod(0o600)
sys.stdout.buffer.write(first)
sys.stdout.buffer.flush()
last = child.stdout.read()
rc = child.wait()
if mode == "drop-ack":
    sys.exit(255)
if mode == "false-exit":
    sys.exit(12)
if mode == "bad-ack":
    last = b"VERIFIED " + b"0" * 64 + b"\n"
sys.stdout.buffer.write(last)
sys.exit(rc)
"""


class Transfers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(f"#!{sys.executable}\n" + FAKE)
        ssh.chmod(0o700)
        self.home = self.root / "remote home ; untouched"
        self.home.mkdir(mode=0o700)
        self.log = self.root / "calls"
        self.folder = self.home / DIRECTORY
        self.path = self.folder / "synthetic.txt"
        self.environment = dict(PATH=str(self.bin), HOME=tmp.name, DEST=str(self.home),
                                MODE="ok", LOG=str(self.log))
        env = patch.dict(os.environ, self.environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.data = b"local test data\n"
        self.entry = dict(name=self.path.name, size=len(self.data), source={"note": "PRIVATE"})
        self.hashes = dict(sha256=hashlib.sha256(self.data).hexdigest(),
                           md5=hashlib.md5(self.data).hexdigest())

    def send(self, stream=None, mode="ok"):
        os.environ["MODE"] = mode
        return local_ssh.upload(
            io.BytesIO(self.data) if stream is None else stream, self.entry, self.hashes,
            host=HOST, directory=DIRECTORY,
        )

    def error(self, code, *args, **kwargs):
        with self.assertRaises(InputProblem) as raised:
            self.send(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertNotIn("PRIVATE", str(raised.exception))
        self.assertFalse(list(self.folder.glob(".ft-incoming-*")))

    def test_pure_validation_blocks_options_hidden_and_escaping_paths(self):
        with patch.object(subprocess, "Popen") as process:
            local_ssh.validate(HOST, DIRECTORY)
            for host in (None, "", "-oFake", "u@host", "lab;ls", "lab\n", "host.example", "127.0.0.1"):
                with self.assertRaisesRegex(InputProblem, "ssh_invalid_host"):
                    local_ssh.validate(host, DIRECTORY)
            for folder in (None, "", ".", "..", "a/../b", "/tmp", "a//b", "a/", "a/.ssh",
                           "~/dir", "a $(echo b)", "a;ls", "a\\b", "a\n", "a" * 181):
                with self.assertRaisesRegex(InputProblem, "ssh_invalid_directory"):
                    local_ssh.validate(HOST, folder)
            self.entry["name"] = "../untrusted"
            self.error("invalid_filename")
            self.entry["name"] = self.path.name
            positioned = io.BytesIO(self.data)
            positioned.seek(1)
            self.error("ssh_invalid_file", positioned)
            self.hashes["sha256"] = "0"
            self.error("ssh_invalid_file")
            process.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_private_nested_directory_single_session_and_identical_skip(self):
        result = self.send()
        self.assertEqual(result, dict(status="verified", existing=False, bytes=len(self.data),
                                      sha256=self.hashes["sha256"]))
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.folder.parent.stat().st_mode), 0o700)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        args = json.loads(self.log.read_text())
        for flag in ("-T", "BatchMode=yes", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes",
                     "ForwardAgent=no", "ControlPath=none", "UpdateHostKeys=no"):
            self.assertIn(flag, args)
        for private in (DIRECTORY, self.path.name, self.hashes["sha256"], "PRIVATE"):
            self.assertNotIn(private, args[-1])
        fingerprint = self.path.stat()
        stream = Mock(wraps=io.BytesIO(self.data))
        self.assertTrue(self.send(stream)["existing"])
        stream.read.assert_not_called()
        self.assertEqual(self.path.stat().st_ino, fingerprint.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, fingerprint.st_mtime_ns)

    def test_larger_stream_never_reads_whole_file_or_writes_a_local_copy(self):
        self.data *= 160001
        self.entry["size"] = len(self.data)
        self.hashes["sha256"] = hashlib.sha256(self.data).hexdigest()
        stream = Mock(wraps=io.BytesIO(self.data))
        self.assertFalse(self.send(stream)["existing"])
        self.assertGreaterEqual(stream.read.call_count, 4)
        self.assertTrue(all(0 < c.args[0] <= 1024**2 for c in stream.read.call_args_list))
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertCountEqual(self.root.iterdir(), [self.bin, self.log, self.home])

    def test_same_size_conflict_and_new_name_race_preserve_other_writer(self):
        self.error("ssh_file_conflict", mode="race")
        self.assertEqual(self.path.read_bytes(), b"another writer")
        self.path.write_bytes(b"x" * len(self.data))
        stream = Mock(wraps=io.BytesIO(self.data))
        self.error("ssh_file_conflict", stream)
        stream.read.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"x" * len(self.data))

    def test_directory_replaced_during_transfer_never_redirects_publication(self):
        self.error("ssh_publish_unknown", mode="moved")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(list((self.folder.parent / "moved").iterdir()), [])

    def test_symlinks_hard_links_and_non_private_targets_never_followed(self):
        outside = self.root / "elsewhere"
        outside.mkdir(mode=0o700)
        (self.home / "research").symlink_to(outside)
        self.error("ssh_target_unsafe")
        self.assertEqual(list(outside.iterdir()), [])
        (self.home / "research").unlink()
        self.folder.mkdir(mode=0o700, parents=True)
        self.folder.parent.chmod(0o755)
        self.error("ssh_target_unsafe")
        self.folder.parent.chmod(0o700)
        other = outside / "target"
        other.write_bytes(self.data)
        other.chmod(0o600)
        self.path.symlink_to(other)
        self.error("ssh_target_unsafe")
        self.path.unlink()
        os.link(other, self.path)
        self.error("ssh_target_unsafe")
        self.path.unlink()
        self.path.write_bytes(self.data)
        self.path.chmod(0o644)
        self.error("ssh_target_unsafe")
        self.assertEqual(other.read_bytes(), self.data)

    def test_source_changes_and_short_reads_do_not_publish(self):
        for data in (self.data[:-1], self.data + b"x", b"x" * len(self.data)):
            self.error("ssh_source_changed", io.BytesIO(data))
            self.assertFalse(self.path.exists())

    def test_dropped_or_false_ack_does_not_retry_or_delete_publication(self):
        for count, mode in enumerate(("drop-ack", "bad-ack", "false-exit"), 1):
            self.error("ssh_publish_unknown", mode=mode)
            self.assertEqual(self.path.read_bytes(), self.data)
            self.assertEqual(len(self.log.read_text().splitlines()), count)
            self.path.unlink()

    def test_final_digest_is_recomputed_after_publication(self):
        self.error("ssh_publish_unknown", mode="corrupt-final")
        self.assertEqual(self.path.read_bytes(), b"!" + self.data[1:])
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_connection_failure_never_sends_file(self):
        stream = Mock(wraps=io.BytesIO(self.data))
        self.error("ssh_transfer_failed", stream, mode="offline")
        stream.read.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_receiver_source_loads_from_zipapp_outside_checkout(self):
        archive = self.root / "client.pyz"
        with zipfile.ZipFile(archive, "w") as package:
            for name in ("__init__", "local_ssh", "intake"):
                path = "fast_transfer/" + name + ".py"
                package.write(ROOT / path, path)
        code = """
import sys, json, io
sys.path.insert(0, sys.argv[1])
from fast_transfer.local_ssh import upload
print(json.dumps(upload(io.BytesIO(sys.stdin.buffer.read()),json.loads(sys.argv[2]),
                        json.loads(sys.argv[3]),host=sys.argv[4],directory=sys.argv[5])))
"""
        result = subprocess.run(
            [sys.executable, "-ISB", "-c", code, archive, json.dumps(self.entry),
             json.dumps(self.hashes), HOST, DIRECTORY], cwd=self.root, input=self.data,
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "verified")
        self.assertEqual(self.path.read_bytes(), self.data)
