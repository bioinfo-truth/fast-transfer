"""Offline tests for local selections, action confirmations and a real terminal."""

from contextlib import redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import Mock, call, patch

from fast_transfer import cli, local_board as ui, local_control as local
from fast_transfer.intake import InputProblem


ROOT = Path(__file__).resolve().parents[1]


def sample(key="a", state="ready"):
    return dict(
        job_id=key * 64, state=state, label="batch-first.txt", total=3, completed=1, failed=0,
        verified_bytes=1024, total_bytes=4096, active=None, current_bytes=0,
    )


class Keyboard(unittest.TestCase):
    def setUp(self):
        self.board = ui.Board()
        self.board.rows = [sample(), sample("b", "paused")]

    def test_selection_follows_the_full_id_across_reordering(self):
        b = self.board
        b.input("KEY_DOWN")
        self.assertEqual(b.selected["job_id"], "b" * 64)
        b.results.put(([sample("b", "paused"), sample("c")], ""))
        b.update(10)
        self.assertEqual(b.cursor, 0)
        b.input("k")
        self.assertEqual(b.selected["job_id"], "c" * 64)
        b.input("j")
        b.input("r")
        self.assertEqual(b.confirm.job_id, "b" * 64)
        b.input("KEY_UP")
        self.assertIsNone(b.confirm)
        self.assertEqual(b.cursor, 0)
        self.assertFalse(b.input("q"))

    def test_key_repeats_expiry_refresh_and_cancel_cannot_command_a_worker(self):
        b = self.board
        with patch.object(b, "start") as start:
            for key in ("n", "s", "KEY_RESIZE", "\n", "\x1b"):
                b.input("s")
                b.input(key)
                b.input("y")
            b.input("c")
            b.deadline = 0
            b.input("y")
            b.input("r")  # ready cannot resume
            b.busy = True
            b.input("s")
            b.input("y")
            start.assert_not_called()
        b.busy = False
        b.input("s")
        with patch.object(ui, "Thread") as thread:
            for key in "yyssyy":
                b.input(key)
            thread.return_value.start.assert_called_once()
            self.assertTrue(b.writing)

    def test_every_control_rechecks_identity_and_state_before_one_dispatch(self):
        for state, key in [("ready", "s"), ("running", "p"), ("paused", "r"),
                           ("interrupted", "r"), ("failed", "t"), ("partial", "t"),
                           ("complete", "t"), ("cancel_pending", "c"), ("paused", "c")]:
            with self.subTest(state=state, key=key):
                row = sample(state=state)
                b = ui.Board()
                b.rows = [row]
                job = Mock(id=row["job_id"])
                job.control.return_value = row
                with patch.object(local, "indexed", return_value=job) as lookup, \
                        patch.object(local, "background") as background, \
                        patch.object(b, "start", side_effect=ui.dispatch):
                    b.input(key)
                    lookup.assert_not_called()
                    b.input("y")
                    b.input("y")
                    lookup.assert_called_once_with(row["job_id"])
                    action = ui.KEYS[key]
                    if key in ("p", "c"):
                        self.assertEqual(job.control.call_args_list, [call("status"), call(action)])
                        background.assert_not_called()
                    else:
                        job.control.assert_called_once_with("status")
                        background.assert_called_once_with(job, action)

    def test_stale_confirm_and_bad_index_are_read_only(self):
        request = ui.Request("a" * 64, "ready", "s")
        for actual, status in [("b", sample()), ("a", sample("b")), ("a", sample(state="paused"))]:
            job = Mock(id=actual * 64)
            job.control.return_value = status
            with patch.object(local, "indexed", return_value=job), patch.object(local, "background") as start:
                self.assertIn("changed", ui.dispatch(request))
                start.assert_not_called()
                job.control.assert_called_once_with("status")
        with patch.object(local, "indexed", side_effect=InputProblem("background_start_unknown")), \
                patch.object(local, "overview", side_effect=OSError("PRIVATE")):
            self.board.load(request)
            self.board.update(10)
            self.assertIsNone(self.board.selected)
            self.assertNotIn("PRIVATE", self.board.notice)

    def test_terminal_states_have_no_unsafe_shortcuts(self):
        for state in ("unavailable", "cancelled", "pausing", "cancelling"):
            self.board.rows = [sample(state=state)]
            for key in ui.KEYS:
                self.board.input(key)
                self.assertIsNone(self.board.confirm)

    def test_narrow_frame_separates_active_bytes_and_pages_failures(self):
        b = self.board
        row = b.rows[0]
        row.update(state="running", active=2, active_name="processing.txt", active_size=2048,
                   current_bytes=1024, failed=2, errors=[
                       {"name": "one.txt", "reason": "local_file_conflict"},
                       {"name": "two.txt", "reason": "unsafe_local_job"},
                   ])
        frame = lambda: "\n".join(line for _, line in ui.layout(b, 40, 12, cli.size))
        for value in ("@aaaaaaaa", "First file  batch-first.txt", "Active #3  processing.txt",
                      "25%", "50%", "local_file_conflict", "1 active"):
            self.assertIn(value, frame())
        b.input("]")
        self.assertIn("unsafe_local_job", frame())
        b.input("[")
        self.assertIn("local_file_conflict", frame())
        row.update(active=None, state="interrupted", interrupted_file=2)
        self.assertIn("Stopped at #3", frame())
        self.assertNotIn("Active #", frame())
        self.assertIn("r resume", frame())

    def test_large_batches_colliding_ids_and_prompt_fit(self):
        b = self.board
        row = b.rows[0]
        row.update(label="x" * 160 + ".txt", active=4999, active_name="file.txt",
                   current_bytes=10, active_size=20, total=5000, completed=4321, state="running")
        b.rows[1]["job_id"] = "a" * 63 + "b"
        self.assertEqual(ui.handle(b.rows, 0), "@" + "a" * 64)
        for width in (40, 41, 42, 56, 80, 120):
            for height in (12, 16, 24):
                for confirm in (False, True):
                    if confirm:
                        b.input("c")
                    frame = [line for _, line in ui.layout(b, width, height, cli.size, True)]
                    self.assertLessEqual(len(frame), height)
                    self.assertLess(max(map(len, frame)), width)
                    self.assertIn("4321/5000", "\n".join(frame))
                    if confirm:
                        self.assertIn("@" + row["job_id"], "".join(frame))
                        self.assertIn("Cannot resume", "\n".join(frame))
                        b.input("n")


class LocalBoard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "batch"
        env = patch.dict(os.environ, HOME=tmp.name, XDG_STATE_HOME=str(self.root / "state"))
        env.start()
        self.addCleanup(env.stop)
        disk = patch("fast_transfer.space.shutil.disk_usage", return_value=Mock(free=20 * 1024**3))
        disk.start()
        self.addCleanup(disk.stop)
        self.data = {"one.txt": b"one", "two.txt": b"two"}

    def submit(self):
        source = dict(
            access="public", record_url="https://example.org/record", version="synthetic",
            checksum_url="https://example.org/checksums",
            redistribution=dict(status="reviewed", basis_url="https://example.org/terms", note="Synthetic"),
        )
        files = [dict(name=name, size=len(data), url="https://example.org/" + name, source=source,
                      sha256=hashlib.sha256(data).hexdigest()) for name, data in self.data.items()]
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(dict(schema_version=1, files=files)))
        local.submit(self.target, manifest, 1024, 30)
        job = local.Job(self.target)
        local.register(job)
        for name, data in self.data.items():
            path = self.target / name
            path.write_bytes(data)
            path.chmod(0o600)
        return job

    def invoke(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["local", "tui", *args]), 0)
        self.assertNotIn("\x1b", out.getvalue())
        self.assertNotIn("https://", out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        return out.getvalue()

    def test_snapshots_are_read_only_for_empty_complete_and_failed_jobs(self):
        with patch.object(local, "background") as start:
            self.assertIn("local submit", self.invoke("--once"))
            self.assertFalse((self.root / "state").exists())
            job = self.submit()
            self.assertIn("local run @" + job.id[:12], self.invoke())
            self.assertEqual(job.execute("run")["state"], "complete")
            self.assertIn("2/2 files", self.invoke("--once"))
            (self.target / "two.txt").write_bytes(b"bad")
            self.assertEqual(job.execute("retry")["state"], "partial")
            original = job.path.read_bytes()
            text = self.invoke("--once", "--no-color")
            for value in ("PARTIAL", "two.txt", "local_file_conflict", "local retry"):
                self.assertIn(value, text)
            self.assertEqual(json.loads(self.invoke("--json")), local.overview())
            self.assertEqual(json.loads(self.invoke("--once", "--json")), local.overview())
            self.assertEqual(job.path.read_bytes(), original)
            start.assert_not_called()

    def test_during_confirmation_a_directory_gets_reused(self):
        old = self.submit()
        b = ui.Board()
        b.rows = ui.read_rows()
        b.input("c")
        self.target.rename(self.root / "moved")
        new = self.submit()
        with patch.object(b, "start", side_effect=b.load):
            b.input("y")
        b.update(10)
        self.assertIn("changed", b.notice)
        self.assertEqual(new.control("status")["state"], "ready")
        self.assertEqual(local.Job(self.root / "moved").control("status")["state"], "ready")
        self.assertNotEqual(old.id, new.id)
        self.assertIn("UNAVAILABLE", self.invoke("--once"))

    def test_pty_pause_resume_resize_and_exit(self):
        job = self.submit()
        master, slave = os.openpty()
        self.addCleanup(os.close, master)

        def resize(height, width):
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))

        resize(16, 56)
        code = ("import sys; sys.path.insert(0,sys.argv[1]); from fast_transfer import cli;"
                "sys.exit(cli.main(['local','tui']))")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-ISB", "-c", code, str(ROOT)], cwd=self.root,
                stdin=slave, stdout=slave, stderr=slave,
                env=dict(os.environ, TERM="xterm-256color", LANG="C.UTF-8"),
            )
        finally:
            os.close(slave)

        def wait_for(text):
            received = bytearray()
            deadline = time.monotonic() + 6
            while text not in received:
                timeout = deadline - time.monotonic()
                if timeout <= 0 or not select.select([master], [], [], timeout)[0]:
                    self.fail((text, received[-800:]))
                received.extend(os.read(master, 16384))

        try:
            wait_for(b"Saved locally")
            os.write(master, b"py")  # pasted y must be discarded
            wait_for(b"y confirm")
            os.write(master, b"n")
            wait_for(b"No action taken")
            self.assertEqual(job.control("status")["state"], "ready")
            os.write(master, b"p")
            wait_for(b"y confirm")
            os.write(master, b"y")
            wait_for(b"Pause requested")
            self.assertEqual(job.control("status")["state"], "paused")
            os.write(master, b"c")
            wait_for(b"Cannot resume")
            resize(8, 32)
            proc.send_signal(signal.SIGWINCH)
            wait_for(b"Resize to")
            os.write(master, b"y")
            resize(16, 56)
            proc.send_signal(signal.SIGWINCH)
            wait_for(b"r resume")
            os.write(master, b"r")
            wait_for(b"May use network")
            os.write(master, b"y")
            wait_for(b"All files verified")
            self.assertEqual(job.control("status")["state"], "complete")
            os.write(master, b"q")
            self.assertEqual(proc.wait(timeout=4), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
