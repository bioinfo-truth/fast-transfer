"""Exercise the real CLI, downloader, checkpoints and worker locks without network access."""

from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli, download
from test_safe_download import Response

ROOT = Path(__file__).resolve().parents[1]


class LocalJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "batch"
        self.manifest = self.root / "input.json"
        source = json.loads((ROOT / "examples/ncbi-ecoli-protein/manifest.json").read_bytes())[
            "files"
        ][0]
        self.data = {"a.bin": b"first", "b.bin": b"other"}
        self.entries = [
            dict(
                source,
                name=k,
                url="https://example.org/" + k,
                size=len(v),
                md5=hashlib.md5(v).hexdigest(),
                sha256=hashlib.sha256(v).hexdigest(),
            )
            for k, v in self.data.items()
        ]
        self.manifest.write_text(json.dumps(dict(schema_version=1, files=self.entries)))
        self.calls = []
        self.fault = {}
        self.get = patch.object(download, "open_public", side_effect=self.open_file)
        self.get.start()
        self.addCleanup(self.get.stop)
        self.disk = patch(
            "fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=20 * 1024**3)
        )
        self.disk.start()
        self.addCleanup(self.disk.stop)

    def open_file(self, url, *args):
        name = url.rsplit("/", 1)[1]
        self.calls.append(name)
        reply = self.fault.get(name, self.data[name])
        if isinstance(reply, Exception):
            raise reply
        return Response(reply), MagicMock(), 0

    def invoke(self, action, *opts, code=0):
        args = (
            [self.manifest, "-o", self.output, *opts]
            if action == "submit"
            else [self.output, *opts]
        )
        out = io.StringIO()
        with redirect_stdout(out):
            result = cli.main(["local", action, *map(str, args), "--json"])
        self.assertEqual(result, code, out.getvalue())
        self.assertNotIn("https://", out.getvalue())
        self.assertNotIn("PRIVATE", out.getvalue())
        return json.loads(out.getvalue())

    def test_offline_submit_paused_cancelled_terminal(self):
        job = self.invoke("submit")
        self.assertEqual((job["state"], job["total_bytes"]), ("ready", 10))
        self.assertEqual(self.invoke("submit", code=1)["reason"], "output_exists")
        self.assertEqual(self.invoke("pause")["state"], "paused")
        state = self.output / ".ft/state.json"
        before = state.read_bytes()
        self.assertEqual(self.invoke("status")["job_id"], job["job_id"])
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(self.invoke("cancel")["state"], "cancelled")
        for action in ("resume", "retry", "run"):
            self.assertEqual(self.invoke(action, code=2)["reason"], "invalid_job_transition")
        self.assertFalse(self.calls)

    def test_partial_retry_only_missing_and_complete_recheck_is_offline(self):
        self.invoke("submit")
        self.manifest.unlink()
        self.fault["a.bin"] = b"wrong"
        row = self.invoke("run", code=2)
        self.assertEqual((row["state"], row["failed"], row["verified_bytes"]), ("partial", 1, 5))
        self.assertEqual(row["files"][0]["reason"], "source_checksum_mismatch")
        self.assertFalse((self.output / "a.bin").exists())
        self.fault.clear()
        row = self.invoke("retry")
        self.assertEqual(row["state"], "complete")
        self.assertEqual(self.invoke("retry"), row)
        self.assertEqual(self.calls, ["a.bin", "b.bin", "a.bin"])
        for name, data in self.data.items():
            self.assertEqual((self.output / name).read_bytes(), data)
        (self.output / "a.bin").write_bytes(b"wrong")
        row = self.invoke("retry", code=2)
        self.assertEqual(row["files"][0]["reason"], "local_file_conflict")
        self.assertEqual((self.output / "a.bin").read_bytes(), b"wrong")
        self.assertEqual(len(self.calls), 3)

    def test_failed_network_error_hidden_and_symlink_never_followed(self):
        self.invoke("submit")
        self.fault["a.bin"] = OSError("PRIVATE")
        (self.output / "b.bin").symlink_to(self.manifest)
        row = self.invoke("run", code=2)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["failed"], 2)
        self.assertEqual(self.calls, ["a.bin"])
        self.assertTrue((self.output / "b.bin").is_symlink())

    def test_budget_limits_and_preflight(self):
        self.invoke("submit", "--max-file-bytes", 4, code=2)
        self.assertFalse(self.output.exists())
        with patch("fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=1)):
            self.invoke("submit", code=2)
        self.assertFalse(self.output.exists())
        self.invoke("submit")
        with patch("fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=1)):
            self.assertEqual(self.invoke("run", code=2)["state"], "failed")
        self.assertFalse(self.calls)

    def test_corrupt_state_or_modified_spec_is_not_authorization(self):
        self.invoke("submit")
        path = self.output / ".ft/spec.json"
        original = path.read_bytes()
        spec = json.loads(original)
        spec["manifest"]["files"][0]["url"] = "https://example.org/other"
        path.write_text(json.dumps(spec))
        self.assertEqual(self.invoke("run", code=2)["reason"], "invalid_local_job")
        path.write_bytes(original)
        path = self.output / ".ft/state.json"
        row = json.loads(path.read_bytes())
        row.update(state="complete")
        path.write_text(json.dumps(row))
        self.assertEqual(self.invoke("status", code=2)["reason"], "invalid_local_job")
        self.assertFalse(self.calls)

    def interrupt(self, action):
        self.invoke("submit")
        original = self.open_file

        def during(url, *args):
            if url.endswith("/b.bin"):
                self.assertEqual(self.invoke("status")["completed"], 1)
                self.assertEqual(self.invoke("resume", code=2)["reason"], "job_busy")
                self.assertEqual(
                    self.invoke(action)["state"], "pausing" if action == "pause" else "cancelling"
                )
            return original(url, *args)

        with patch.object(download, "open_public", side_effect=during):
            row = self.invoke("run", code=2)
        self.assertEqual(row["completed"], 1)
        self.assertEqual((self.output / "a.bin").read_bytes(), b"first")
        self.assertFalse((self.output / "b.bin").exists())
        self.assertFalse(list((self.output / ".ft/parts").iterdir()))
        return row

    def test_inflight_pause_then_resume(self):
        self.assertEqual(self.interrupt("pause")["state"], "paused")
        self.assertEqual(self.invoke("resume")["state"], "complete")
        self.assertEqual(self.calls, ["a.bin", "b.bin", "b.bin"])

    def test_inflight_cancel_keeps_verified_files(self):
        self.assertEqual(self.interrupt("cancel")["state"], "cancelled")
        self.assertEqual(self.invoke("cancel")["state"], "cancelled")

    def crash(self, phase):
        self.invoke("submit")
        # A fresh interpreter exits without finally blocks. No source sockets.
        code = """
import sys,os
sys.path[:0]=[sys.argv[1],sys.argv[1]+"/tests"]
from pathlib import Path
from unittest.mock import MagicMock
from fast_transfer import local_jobs,download,space
from test_safe_download import Response
space.shutil.disk_usage=lambda *args: MagicMock(free=20*1024**3)
download.open_public=lambda *args:(Response(b"first"),MagicMock(),0)
link=os.link
def stop(*args):
    if sys.argv[3]=="after":
        link(*args)
    os._exit(71)
os.link=stop
local_jobs.Job(Path(sys.argv[2])).execute("run")
"""
        child = subprocess.run(
            [sys.executable, "-ISB", "-c", code, str(ROOT), str(self.output), phase],
            cwd=self.root,
            timeout=15,
        )
        self.assertEqual(child.returncode, 71)
        status = self.invoke("status")
        self.assertEqual(status["state"], "interrupted")
        self.assertEqual(status["current_bytes"], 5)

    def test_worker_lost_before_publish(self):
        self.crash("before")
        self.assertEqual(self.invoke("resume")["state"], "complete")
        self.assertEqual(self.calls, ["a.bin", "b.bin"])

    def test_worker_lost_after_publish_rechecks_file(self):
        self.crash("after")
        self.assertEqual(self.invoke("resume")["state"], "complete")
        self.assertEqual(self.calls, ["b.bin"])

    def test_packaged_client_outside_checkout(self):
        tool = self.root / "ft"
        subprocess.run(
            [sys.executable, "-ISB", str(ROOT / "scripts/build-client.py"), "--output", str(tool)],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

        def cmd(*args):
            return json.loads(
                subprocess.check_output([tool, "--json", "local", *args], cwd=self.root)
            )

        row = cmd("submit", self.manifest, "-o", self.output)
        self.assertEqual(row, cmd("status", self.output))
        self.assertEqual(cmd("pause", self.output)["state"], "paused")
        self.assertEqual(cmd("cancel", self.output)["state"], "cancelled")
