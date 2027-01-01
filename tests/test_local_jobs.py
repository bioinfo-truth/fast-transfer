"""Exercise the real CLI, downloader, checkpoints and worker locks without network access."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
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
        env = patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "registry"))
        env.start()
        self.addCleanup(env.stop)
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

    def test_metadata_failure_never_leaves_a_half_written_job(self):
        from fast_transfer import local_jobs

        save = local_jobs.save
        for target in ("spec.json", "state.json"):
            def fail_write(path, record):
                save(path, record)
                if path.name == target:
                    raise OSError("simulated failure after metadata write")
            with self.subTest(target=target), patch.object(local_jobs,"save",side_effect=fail_write):
                self.invoke("submit", code=2)
                self.assertFalse(self.output.exists())
                self.assertEqual(list(self.root.glob(".ft-submit-*")),[])
        with patch("fast_transfer.local_jobs.os.rename",side_effect=OSError("disk full")):
            self.invoke("submit",code=2)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.invoke("submit")["state"],"ready")
        self.assertEqual(self.calls,[])

    def test_concurrent_destination_is_never_replaced_or_removed(self):
        from fast_transfer import local_jobs

        save = local_jobs.save
        def competing_writer(path,record):
            save(path,record)
            if path.name == "state.json":
                self.output.mkdir()
                (self.output/"other.txt").write_text("other owner")
        with patch.object(local_jobs,"save",side_effect=competing_writer):
            self.assertEqual(self.invoke("submit",code=1)["reason"],"output_exists")
        self.assertEqual((self.output/"other.txt").read_text(),"other owner")
        self.assertFalse((self.output/".ft").exists())
        self.assertFalse(list(self.root.glob(".ft-submit-*")))

    def test_no_nested_job_in_a_private_ledger(self):
        self.invoke("submit")
        self.output = self.output/".ft"/"other"
        self.assertEqual(self.invoke("submit",code=2)["reason"],"unsafe_local_job")
        self.assertFalse(self.output.exists())

    def test_retry_removes_unvisited_credit_but_preserves_previous_receipts(self):
        from fast_transfer import local_control, local_jobs

        self.invoke("submit")
        done = self.invoke("run")
        (self.output / "b.bin").unlink()
        job = local_jobs.Job(self.output)

        def cancel(entry, count, index, checking):
            self.assertTrue(checking)
            status = local_control.overview([done["job_id"]])["jobs"][0]
            self.assertEqual(status["active_name"], "a.bin")
            self.assertEqual(status["active_phase"], "checking")
            self.assertEqual(status["active_size"], 5)
            self.assertEqual(status["completed"], 0)
            self.assertEqual(status["verified_bytes"], 0)
            self.assertEqual(self.invoke("cancel")["state"], "cancelling")

        row = job.execute("retry", cancel)
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(row["files"][1]["phase"], "pending")
        self.assertLessEqual(row["verified_bytes"], 5)
        with job.locked() as record:
            self.assertEqual(record["receipts"][1]["sha256"], self.entries[1]["sha256"])
        self.assertEqual(self.calls, ["a.bin", "b.bin"])

    def test_index_snapshot_is_scoped_and_worker_crash_exposes_no_active_file(self):
        from fast_transfer import local_control

        job = self.invoke("submit")
        self.assertEqual(local_control.overview([])["jobs"], [])
        state = self.output / ".ft/state.json"
        value = json.loads(state.read_text())
        value.update(state="running", active=1, current_bytes=4)
        state.write_text(json.dumps(value))
        row = local_control.overview([job["job_id"]])["jobs"][0]
        self.assertEqual(
            (row["state"], row["active"], row["active_name"]), ("interrupted", None, None)
        )
        self.assertEqual((row["interrupted_file"], row["current_bytes"]), (1, 4))
        self.assertFalse(self.calls)

    def test_large_local_batch_private_limits_unchanged_and_details_on_rejection(self):
        from fast_transfer import intake, local_jobs

        files = [dict(self.entries[0], name=f"sample{i}.bin") for i in range(101)]
        data = dict(schema_version=1, files=files)
        self.manifest.write_text(json.dumps(data))
        self.assertEqual(intake.assess(data)["status"], "rejected")
        self.assertEqual(self.invoke("submit")["total"], 101)
        self.assertEqual(
            local_jobs.assess_local(dict(data, files=files * 50))["reasons"],
            ["too_many_local_files"],
        )
        del files[2]["source"]
        self.manifest.write_text(json.dumps(data))
        row = self.invoke("submit", code=2)
        self.assertEqual(row["files"][2]["reasons"][0]["code"], "source_provenance_required")
        self.assertFalse(self.calls)

    def test_invalid_json_command_never_echoes_values_and_ready_has_copyable_next_step(self):
        from contextlib import redirect_stderr

        for args in (
            ["local", "status"],
            ["local", "list", "--interval", "PRIVATE"],
            ["--badflag", "https://example.org/PRIVATE"],
            ["local", "can", "x"],
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                result = self.local(*args[1:], code=2) if args[0] == "local" else None
                if result is None:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(cli.main([*args, "--json"]), 2)
                    self.assertNotIn("PRIVATE", out.getvalue())
                    result = json.loads(out.getvalue())
            self.assertEqual(result["reason"], "invalid_arguments")
            self.assertEqual(err.getvalue(), "")
        out = io.StringIO()
        with patch.object(sys, "argv", ["./bin/my client"]), redirect_stdout(out):
            self.assertEqual(
                cli.main(["local", "submit", str(self.manifest), "-o", str(self.output)]), 0
            )
        self.assertIn("Download has not started", out.getvalue())
        self.assertIn("'./bin/my client' local run @", out.getvalue())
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

    def local(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out):
            status = cli.main(["local", *map(str, args), "--json"])
        self.assertEqual(status, code, out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        self.assertNotIn("https://", out.getvalue())
        return json.loads(out.getvalue())

    def test_index_lookup_and_controls_keep_jobs_separate(self):
        self.assertEqual(self.local("list")["jobs"], [])
        self.assertFalse((self.root / "registry").exists())
        a = self.invoke("submit")
        b = self.local("submit", self.manifest, "-o", self.root / "other")
        self.assertNotEqual(a["job_id"], b["job_id"])
        self.assertEqual(self.local("status", "@" + a["job_id"][:8]), a)
        self.local("pause", "@" + b["job_id"])
        rows = self.local("list", "--watch")["jobs"]
        self.assertEqual(
            {r["job_id"]: r["state"] for r in rows}, {a["job_id"]: "ready", b["job_id"]: "paused"}
        )
        self.assertFalse(self.calls)
        self.assertEqual(self.local("run", "@" + a["job_id"][:12])["state"], "complete")
        self.assertEqual(self.local("status", "@" + b["job_id"])["state"], "paused")
        self.assertEqual(self.local("status", "@dead", code=2)["reason"], "invalid_job_id")

    def test_id_does_not_follow_reused_directory_and_can_register_move(self):
        job = self.invoke("submit")
        moved = self.root / "moved"
        self.output.rename(moved)
        replacement = self.invoke("submit")
        handle = "@" + job["job_id"][:12]
        self.assertEqual(self.local("cancel", handle, code=2)["reason"], "job_identity_changed")
        self.assertEqual(self.invoke("status"), replacement)
        self.assertCountEqual(
            [r["state"] for r in self.local("list")["jobs"]], ["unavailable", "ready"]
        )
        self.assertEqual(self.local("register", moved), job)
        self.assertEqual(self.local("status", handle), job)
        self.assertFalse(self.calls)

    def test_ambiguous_prefix_and_bad_registry_entry_fail_closed(self):
        job = self.invoke("submit")
        key = job["job_id"]
        index = self.root / "registry/fast-transfer/local-jobs"
        other = key[:-1] + ("0" if key[-1] != "0" else "1")
        (index / (other + ".json")).symlink_to(self.manifest)
        self.assertEqual(self.local("run", "@" + key[:12], code=2)["reason"], "ambiguous_job_id")
        self.assertEqual(self.local("status", "@" + key), job)
        self.assertCountEqual(
            [r["state"] for r in self.local("list")["jobs"]], ["ready", "unavailable"]
        )
        self.assertFalse(self.calls)

    def test_index_failure_preserves_directory_workflow(self):
        index = self.root / "registry/fast-transfer/local-jobs"
        index.mkdir(parents=True)
        index.chmod(0o755)
        row = self.invoke("submit")
        self.assertEqual(row.pop("warning"), "registration_failed")
        self.assertEqual(self.invoke("status"), row)
        self.assertFalse(list(index.iterdir()))
        index.chmod(0o700)
        self.assertEqual(self.local("register", self.output), row)
        self.assertEqual(len(self.local("list")["jobs"]), 1)

    def test_monitor_only_emits_changes_and_exits_on_terminal_snapshot(self):
        from fast_transfer.local_control import monitor

        samples = [{"state": "running", "current_bytes": n} for n in (1, 1, 5)]
        samples.append({"state": "complete"})
        emitted = []
        with patch("fast_transfer.local_control.time.sleep") as sleep:
            monitor(iter(samples).__next__, emitted.append, True, 2)
        self.assertEqual(emitted, [samples[0], samples[2], samples[3]])
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(
            self.local("list", "--watch", "--interval", "0", code=2)["reason"],
            "invalid_watch_interval",
        )

    def test_packaged_background_worker_persists_after_command_and_respects_lock(self):
        from fast_transfer.local_jobs import directory, acquire

        tool = self.root / "ft"
        subprocess.run(
            [sys.executable, "-ISB", str(ROOT / "scripts/build-client.py"), "--output", str(tool)],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        row = self.invoke("submit")
        handle = "@" + row["job_id"][:12]
        # Real subprocess and real hashes. All inputs are already local.
        for name, data in self.data.items():
            path = self.output / name
            path.write_bytes(data)
            path.chmod(0o600)

        def cmd(*args, code=0):
            done = subprocess.run(
                [tool, "--json", "local", *args], cwd=self.root, capture_output=True, timeout=10
            )
            self.assertEqual(done.returncode, code, (done.stdout, done.stderr))
            self.assertEqual(done.stderr, b"")
            return [json.loads(line) for line in done.stdout.splitlines()]

        with directory(self.output / ".ft/parts") as fd:
            self.assertTrue(acquire(fd))
            self.assertEqual(cmd("run", handle, "-b", code=2)[0]["reason"], "job_busy")
        self.assertEqual(cmd("status", handle)[0]["state"], "ready")
        started = cmd("run", handle, "--background")[0]
        self.assertEqual(
            started, dict(schema_version=1, job_id=row["job_id"], state="started", background=True)
        )
        final = cmd("status", handle, "--watch", "--interval", "1")[-1]
        self.assertEqual((final["state"], final["completed"]), ("complete", 2))
        self.assertEqual(cmd("run", handle, "-b", code=2)[0]["reason"], "invalid_job_transition")
        self.assertFalse(self.calls)

    def test_detached_worker_can_be_paused_after_launcher_exits(self):
        # Only the source transport is replaced in this temporary checkout.
        # The first GET cannot finish until the launching process has exited.
        import shutil

        src = self.root / "src"
        src.mkdir()
        shutil.copytree(
            ROOT / "fast_transfer",
            src / "fast_transfer",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        gate = self.root / "release"
        with (src / "fast_transfer/download.py").open("a") as module:
            module.write("""
import io
from email.message import Message
from types import SimpleNamespace
class Synthetic(io.BytesIO):
    headers=Message()
    def getheader(self, name, default=None):
        return default

def open_public(url, deadline):
    gate=Path(__file__).resolve().parents[2]/"release"
    end=time.monotonic()+10
    while not gate.exists():
        if time.monotonic()>end:
            raise TimeoutError()
        time.sleep(0.02)
    reply=Synthetic(b"first" if url.endswith("a.bin") else b"other")
    return reply,SimpleNamespace(sock=None,close=lambda:None),0
""")
        row = self.invoke("submit")
        handle = "@" + row["job_id"][:12]

        def cmd(*args, code=0):
            main = "import sys;sys.path.insert(0,'.');from fast_transfer.cli import main;sys.exit(main())"
            proc = subprocess.run(
                [sys.executable, "-ISB", "-c", main, "local", *args, "--json"],
                cwd=src,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, code, proc.stdout)
            return json.loads(proc.stdout.splitlines()[-1])

        try:
            self.assertEqual(cmd("run", handle, "-b")["state"], "started")
            self.assertEqual(cmd("list")["jobs"][0]["state"], "running")
            self.assertEqual(cmd("resume", handle, "-b", code=2)["reason"], "job_busy")
            self.assertEqual(cmd("pause", handle)["state"], "pausing")
        finally:
            gate.touch()
        self.assertEqual(cmd("status", handle, "--watch", "--interval", "1")["state"], "paused")
        self.assertEqual(cmd("resume", handle, "-b")["state"], "started")
        self.assertEqual(cmd("status", handle, "--watch", "--interval", "1")["state"], "complete")
        for name, data in self.data.items():
            self.assertEqual((self.output / name).read_bytes(), data)
