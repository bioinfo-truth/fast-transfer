"""Exercise the packaged MCP server over real OS pipes with synthetic local jobs."""

import hashlib
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fast_transfer import local_control, local_jobs

ROOT = Path(__file__).resolve().parents[1]
VERSION = "io.modelcontextprotocol/protocolVersion"
CAPS = "io.modelcontextprotocol/clientCapabilities"
MODERN = {VERSION: "2026-07-28", CAPS: {}}
CLIENT = {"name": "test-client", "version": "1"}
DATA = b"synthetic"


def entry(i):
    origin = "https://example.invalid/PRIVATE/"
    return {
        "name": f"PRIVATE-{i}.dat",
        "url": origin + str(i),
        "size": len(DATA),
        "sha256": hashlib.sha256(DATA).hexdigest(),
        "source": {
            "access": "public",
            "record_url": origin + "record",
            "version": "PRIVATE-1",
            "checksum_url": origin + "hash",
            "redistribution": {
                "status": "reviewed",
                "basis_url": origin + "license",
                "note": "PRIVATE fixture",
            },
        },
    }


class Stdio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tool = Path(tmp.name) / "ft"
        subprocess.run(
            [sys.executable, "-ISB", ROOT / "scripts/build-client.py", "--output", cls.tool],
            cwd=tmp.name,
            check=True,
            capture_output=True,
            timeout=15,
            env={"PATH": os.defpath, "HOME": tmp.name, "XDG_STATE_HOME": tmp.name},
        )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = self.root / "PRIVATE-home"
        home.mkdir()
        self.env = {
            "PATH": os.defpath,
            "TMPDIR": tmp.name,
            "HOME": str(home),
            "XDG_STATE_HOME": str(self.root / "PRIVATE-registry"),
            "FAST_TRANSFER_TOKEN_FILE": str(self.root / "PRIVATE-token"),
        }
        env = patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.sequence = 0
        self.meta = MODERN

    def job(self, directory="PRIVATE-output", count=1):
        src = self.root / "PRIVATE-manifest.json"
        src.write_text(json.dumps({"schema_version": 1, "files": [entry(i) for i in range(count)]}))
        path = self.root / directory
        # Exercise the real registry, not the test host's free-space budget.
        with patch("fast_transfer.space.shutil.disk_usage") as usage:
            usage.return_value.free = 20 * 1024**3
            local_jobs.submit(path, src, 100, 5)
        job = local_jobs.Job(path)
        local_control.register(job)
        return job

    def start(self, *options):
        self.proc = subprocess.Popen(
            [self.tool, "mcp", *options],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            cwd=self.root,
            env=self.env,
        )
        self.addCleanup(self.close, self.proc)

    def close(self, proc):
        with proc:
            proc.stdin.close()
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                self.fail("MCP server did not exit at EOF")
            self.assertEqual(proc.stderr.read(), b"")
            self.assertEqual(proc.stdout.read(), b"", "extra output or notification response")
            self.assertEqual(code, 0)

    def send(self, value):
        line = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.proc.stdin.write(line + b"\n")
        self.proc.stdin.flush()

    def receive(self):
        self.assertTrue(select.select([self.proc.stdout], [], [], 6)[0], "no flushed response")
        raw = self.proc.stdout.readline()
        self.assertTrue(raw.endswith(b"\n"), "server closed before returning a complete line")
        for private in (
            b"PRIVATE",
            b"https://",
            b"example.invalid",
            bytes(self.root),
            hashlib.sha256(DATA).hexdigest().encode(),
        ):
            self.assertNotIn(private, raw)
        row = json.loads(raw)
        self.assertEqual(row["jsonrpc"], "2.0")
        self.assertNotEqual("result" in row, "error" in row)
        return row

    def rpc(self, method, params=None, *, code=None):
        self.sequence += 1
        req = {"id": self.sequence, "jsonrpc": "2.0", "method": method}
        if self.meta:
            req["params"] = {"_meta": self.meta, **(params or {})}
        elif params is not None:
            req["params"] = params
        self.send(req)
        row = self.receive()
        self.assertEqual(row["id"], self.sequence)
        if code:
            self.assertEqual(row["error"]["code"], code, row)
            return row["error"]
        result = row["result"]
        if self.meta:
            self.assertEqual(result["resultType"], "complete")
            self.assertEqual(
                result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "fast-transfer"
            )
        return result

    def call(self, name, *, error=None, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertIs(result["isError"], error is not None, result)
        data = result["structuredContent"]
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), data)
        if error:
            self.assertEqual(data["reason"], error)
        return data

    def initialize(self, version="2025-11-25"):
        self.meta = None
        return self.rpc(
            "initialize",
            {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": CLIENT,
            },
        )

    def test_handshake_notifications_and_no_tool_calls_from_notifications(self):
        job = self.job()
        self.start("--job", job.id, "--allow-control")
        self.meta = None
        self.rpc("tools/list", code=-32602)
        self.assertEqual(self.rpc("ping"), {})
        self.rpc("initialize", {}, code=-32602)
        hello = self.initialize()
        self.assertEqual(hello["protocolVersion"], "2025-11-25")
        self.assertEqual(set(hello["capabilities"]), {"tools"})
        self.rpc("tools/list", code=-32602)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 123, "reason": "PRIVATE"},
            }
        )
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "local_cancel",
                    "arguments": {"job_id": job.id, "confirm": True},
                },
            }
        )
        self.assertEqual(self.call("local_status", job_id=job.id)["state"], "ready")
        self.rpc("initialize", {}, code=-32600)
        self.rpc("resources/read", {"uri": "PRIVATE"}, code=-32601)
        self.assertEqual(self.rpc("ping"), {})

    def test_handshake_negotiation(self):
        for requested, selected in (("2025-06-18", "2025-06-18"), ("2099-01-01", "2025-11-25")):
            self.start()
            self.assertEqual(self.initialize(requested)["protocolVersion"], selected)
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertEqual(self.call("local_list")["jobs"], [])

    def test_stateless_discovery_and_per_request_validation(self):
        self.start()
        discovery = self.rpc("server/discover")
        self.assertIn("2026-07-28", discovery["supportedVersions"])
        self.assertEqual(set(discovery["capabilities"]), {"tools"})
        self.rpc("tools/list", {"_meta": {VERSION: "2026-07-28"}}, code=-32602)
        error = self.rpc("tools/list", {"_meta": {VERSION: "2099-01-01", CAPS: {}}}, code=-32022)
        self.assertEqual(error["data"]["requested"], "2099-01-01")
        self.assertIn("2026-07-28", error["data"]["supported"])
        self.rpc("ping", code=-32601)
        self.meta = None
        self.rpc("tools/list", code=-32602)
        self.meta = MODERN
        self.assertEqual(self.call("local_list")["jobs"], [])

    def test_default_read_only_tools_and_projected_results(self):
        job = self.job()
        before = job.path.read_bytes()
        self.start()
        listing = self.rpc("tools/list")
        self.assertEqual(listing, self.rpc("tools/list"))
        self.assertEqual([t["name"] for t in listing["tools"]], ["local_list", "local_status"])
        for spec in listing["tools"]:
            self.assertIs(spec["inputSchema"]["additionalProperties"], False)
            self.assertIs(spec["annotations"]["readOnlyHint"], True)
        results = self.call("local_list")["jobs"]
        self.assertEqual([r["job_id"] for r in results], [job.id])
        self.assertNotIn("files", results[0])
        snapshot = self.call("local_status", job_id=job.id)
        self.assertEqual(snapshot["files"], [{"index": 0, "phase": "pending", "size": len(DATA)}])
        for name in (
            "local_run",
            "local_pause",
            "local_cancel",
            "local_retry",
            "local_resume",
            "local_verify",
            "local_submit",
            "PRIVATE",
        ):
            self.rpc(
                "tools/call",
                {"name": name, "arguments": {"job_id": job.id, "confirm": True}},
                code=-32602,
            )
        self.assertEqual(before, job.path.read_bytes())

    def test_command_discovery_and_permission_help(self):
        for argv in ([], ["--help"], ["mcp", "--help"]):
            done = subprocess.run(
                [self.tool, *argv],
                cwd=self.root,
                env=self.env,
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertIn("mcp", done.stdout.lower())
            self.assertIn("stdio", done.stdout.lower())
            self.assertEqual(done.stderr, "")
        help_text = " ".join(done.stdout.split())
        for expected in (
            "local_list",
            "local_status",
            "local list --json",
            "confirm=true",
            "--allow-verify",
            "--allow-download",
            "--allow-control",
            "Close stdin",
        ):
            self.assertIn(expected, help_text)

    def test_invalid_scope_fails_before_protocol_start(self):
        for flags in (
            ["--allow-control"],
            ["--allow-download"],
            ["--allow-verify"],
            ["--job", "12345678"],
            ["--job", "PRIVATE-path"],
        ):
            r = subprocess.run(
                [self.tool, "mcp", *flags],
                check=False,
                input=b"",
                capture_output=True,
                cwd=self.root,
                env=self.env,
                timeout=5,
            )
            self.assertEqual(r.returncode, 2)
            self.assertEqual(r.stdout, b"")
            self.assertNotIn(b"PRIVATE", r.stderr)
            self.assertIn(b"local list --json", r.stderr)

    def test_json_startup_errors_use_only_stderr(self):
        for flags, reason in (
            (["--json", "mcp", "--allow-download"], "invalid_job_scope"),
            (["mcp", "--job", "PRIVATE", "--json"], "invalid_job_scope"),
            (["--no-color", "--json", "mcp", "--PRIVATE"], "invalid_arguments"),
            (["mcp", "--json", "--job"], "invalid_arguments"),
        ):
            result = subprocess.run(
                [self.tool, *flags],
                input=b"",
                capture_output=True,
                check=False,
                cwd=self.root,
                env=self.env,
                timeout=5,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(
                json.loads(result.stderr),
                {"schema_version": 1, "status": "rejected", "reason": reason},
            )
        self.start("--json")
        self.assertEqual(self.call("local_list")["jobs"], [])

    def test_registry_failure_is_not_a_single_unavailable_job(self):
        job = self.job()
        index = local_control.index_root()
        state_home = self.env["XDG_STATE_HOME"]
        for scope in ([], ["--job", job.id]):
            with self.subTest(scoped=bool(scope)):
                self.env["XDG_STATE_HOME"] = state_home
                index.chmod(0o755)
                self.start(*scope)
                self.call("local_list", error="registry_unavailable")
                index.chmod(0o700)
                self.assertEqual(len(self.call("local_list")["jobs"]), 1)
                self.env["XDG_STATE_HOME"] = "PRIVATE-relative"
                self.start(*scope)
                self.call("local_list", error="registry_unavailable")

    def test_unavailable_label_or_unknown_state_blocks_every_action(self):
        job = self.job()
        other = self.job("PRIVATE-other")
        file = job.root / entry(0)["name"]
        file.write_bytes(DATA)
        file.chmod(0o600)
        self.start(
            "--job",
            job.id,
            "--job",
            other.id,
            "--allow-control",
            "--allow-verify",
            "--allow-download",
        )
        label = job.meta / "label.json"
        local_jobs.save(label, {"job_id": "PRIVATE", "label": "PRIVATE"})
        for issue in ("broken_label", "unknown_state"):
            with self.subTest(issue=issue):
                if issue == "unknown_state":
                    label.unlink()
                    record = local_jobs.read(job.path)
                    record["state"] = "PRIVATE-new-state"
                    local_jobs.save(job.path, record)
                before = job.path.read_bytes()
                rows = {r["job_id"]: r for r in self.call("local_list")["jobs"]}
                self.assertEqual(rows[job.id], {"job_id": job.id, "state": "unavailable"})
                self.assertEqual(rows[other.id]["state"], "ready")
                self.call("local_status", job_id=job.id, error="job_unavailable")
                for name in ("verify", "pause", "cancel", "run", "resume", "retry"):
                    self.call("local_" + name, job_id=job.id, confirm=True, error="job_unavailable")
                self.assertEqual(job.path.read_bytes(), before)
                self.assertEqual(file.read_bytes(), DATA)

    def test_permissions_confirmation_and_repeated_controls(self):
        job = self.job()
        other = self.job("other")
        self.start("--job", "@" + job.id, "--allow-control")
        tools = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
        self.assertEqual(set(tools), {"local_list", "local_status", "local_pause", "local_cancel"})
        self.assertTrue(tools["local_cancel"]["annotations"]["destructiveHint"])
        self.assertEqual([r["job_id"] for r in self.call("local_list")["jobs"]], [job.id])
        self.call("local_status", job_id=other.id, error="job_unavailable")
        self.call("local_cancel", job_id=other.id, confirm=True, error="job_unavailable")
        for bad in ("@" + job.id, job.id[:12], str(job.root), [job.id], 1, None):
            self.call("local_cancel", job_id=bad, confirm=True, error="invalid_job_id")
        for bad in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "true"}):
            self.call("local_cancel", job_id=job.id, error="confirmation_required", **bad)
        self.call(
            "local_cancel",
            job_id=job.id,
            confirm=True,
            path="PRIVATE",
            error="unexpected_arguments",
        )
        self.assertEqual(job.control("status")["state"], "ready")
        for action, state in (("pause", "paused"), ("cancel", "cancelled")):
            for _ in range(2):
                result = self.call("local_" + action, job_id=job.id, confirm=True)
                self.assertEqual(result["state"], state)
        self.call("local_pause", job_id=job.id, confirm=True, error="job_not_pausable")
        self.assertEqual(other.control("status")["state"], "ready")

    def test_reused_directory_never_redirects_a_control(self):
        job = self.job()
        self.start("--job", job.id, "--allow-control")
        self.assertEqual(self.call("local_status", job_id=job.id)["state"], "ready")
        job.root.rename(self.root / "PRIVATE-moved")
        replacement = self.job()
        self.assertEqual(
            self.call("local_list")["jobs"], [{"job_id": job.id, "state": "unavailable"}]
        )
        self.call("local_cancel", job_id=job.id, confirm=True, error="job_unavailable")
        self.assertEqual(replacement.control("status")["state"], "ready")

    def test_pagination_and_real_offline_verify(self):
        job = self.job(count=102)
        before = job.path.read_bytes()
        self.start("--job", job.id, "--allow-verify")
        first = self.call("local_status", job_id=job.id)
        self.assertEqual(len(first["files"]), 100)
        second = self.call("local_status", job_id=job.id, offset=first["next_offset"])
        self.assertEqual([r["index"] for r in second["files"]], [100, 101])
        self.assertNotIn("next_offset", second)
        for bad in ({"offset": -1}, {"offset": False}, {"failed_only": 1}):
            self.call("local_status", job_id=job.id, error="invalid_page", **bad)
        self.call("local_verify", job_id=job.id, error="confirmation_required")
        with local_jobs.directory(job.parts) as fd:
            self.assertTrue(local_jobs.acquire(fd))
            self.call("local_verify", job_id=job.id, confirm=True, error="job_busy")
        result = self.call("local_verify", job_id=job.id, confirm=True)
        self.assertEqual((result["recorded_state"], result["state"]), ("ready", "failed"))
        self.assertEqual(result["failed"], 102)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["files"][0]["reason"], "local_file_missing")
        self.assertEqual(job.path.read_bytes(), before)

    def test_list_pages_and_scoped_multiple_jobs(self):
        jobs = [self.job(str(i)).id for i in range(26)]
        self.start()
        first = self.call("local_list")
        second = self.call("local_list", after=first["next_after"])
        self.assertEqual(len(first["jobs"]), 25)
        self.assertEqual([j["job_id"] for j in first["jobs"] + second["jobs"]], sorted(jobs))
        self.assertNotIn("next_after", second)
        self.start("--job", jobs[0], "--job", jobs[1])
        self.assertEqual([j["job_id"] for j in self.call("local_list")["jobs"]], sorted(jobs[:2]))

    def test_mixed_batch_failed_only_pages_keep_file_indices_and_hide_labels(self):
        job = self.job(count=207)
        local_jobs.save(job.meta / "label.json", {"job_id": job.id, "label": "PRIVATE batch"})
        for i, item in enumerate(job.entries):
            file = job.root / item["name"]
            file.write_bytes(DATA if i % 2 else b"x" * len(DATA))
            file.chmod(0o600)
        self.assertEqual(job.execute("run")["state"], "partial")
        record = local_jobs.read(job.path)
        record["results"][0]["reason"] = "private_provider_feedback"
        local_jobs.save(job.path, record)
        self.start()
        self.assertEqual(self.call("local_list")["jobs"][0]["state"], "partial")
        first = self.call("local_status", job_id=job.id, failed_only=True)
        self.assertEqual((first["completed"], first["failed"], first["total"]), (103, 104, 207))
        self.assertEqual(first["files"][0]["reason"], "file_failed")
        self.assertEqual(first["files"][1]["reason"], "local_file_conflict")
        second = self.call(
            "local_status", job_id=job.id, failed_only=True, offset=first["next_offset"]
        )
        self.assertNotIn("next_offset", second)
        self.assertEqual(
            [r["index"] for r in first["files"] + second["files"]], list(range(0, 207, 2))
        )

    def test_two_stdio_clients_cannot_start_the_same_ready_job_twice(self):
        job = self.job()
        file = job.root / entry(0)["name"]
        file.write_bytes(DATA)
        file.chmod(0o600)
        clients = []
        for _ in range(2):
            self.start("--job", job.id, "--allow-download")
            clients.append(self.proc)
        for proc in clients:
            self.proc = proc
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "_meta": MODERN,
                        "name": "local_run",
                        "arguments": {"job_id": job.id, "confirm": True},
                    },
                }
            )
        replies = []
        for proc in clients:
            self.proc = proc
            replies.append(self.receive()["result"])
        self.assertCountEqual([reply["isError"] for reply in replies], [True, False])
        success, failure = sorted(replies, key=lambda row: row["isError"])
        self.assertEqual(success["structuredContent"]["state"], "started")
        self.assertIn(
            failure["structuredContent"]["reason"], ("invalid_job_transition", "job_busy")
        )
        self.assertEqual(self.finished(job.id)["state"], "complete")
        self.assertEqual(file.read_bytes(), DATA)

    def finished(self, job_id):
        deadline = time.monotonic() + 6
        while True:
            result = self.call("local_status", job_id=job_id, failed_only=True)
            if result["state"] != "running":
                return result
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_real_background_run_and_retry_with_existing_files(self):
        job = self.job()
        file = job.root / entry(0)["name"]
        file.write_bytes(DATA)
        file.chmod(0o600)
        self.start("--job", job.id, "--allow-download", "--allow-verify")
        self.call("local_run", job_id=job.id, error="confirmation_required")
        self.call(
            "local_run", job_id=job.id, confirm=True, url="PRIVATE", error="unexpected_arguments"
        )
        self.rpc("tools/call", {"name": "local_cancel"}, code=-32602)
        self.assertEqual(
            self.call("local_verify", job_id=job.id, confirm=True)["state"], "complete"
        )
        self.assertEqual(job.control("status")["state"], "ready")
        for action, expected in (("local_run", "complete"), ("local_retry", "failed")):
            if action == "local_retry":
                file.write_bytes(b"X" * len(DATA))
            started = self.call(action, job_id=job.id, confirm=True)
            self.assertEqual((started["state"], started["background"]), ("started", True))
            result = self.finished(job.id)
            self.assertEqual(result["state"], expected)
        self.assertEqual(result["files"][0]["reason"], "local_file_conflict")
        self.call("local_resume", job_id=job.id, confirm=True, error="invalid_job_transition")
        self.assertEqual(file.read_bytes(), b"X" * len(DATA))

    def test_incomplete_frame_at_eof_cannot_authorize_a_control(self):
        job = self.job()
        packet = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": MODERN,
                "name": "local_cancel",
                "arguments": {"job_id": job.id, "confirm": True},
            },
        }
        proc = subprocess.run(
            [self.tool, "mcp", "--job", job.id, "--allow-control"],
            input=json.dumps(packet).encode(),
            capture_output=True,
            timeout=5,
            cwd=self.root,
            env=self.env,
            check=True,
        )
        self.assertEqual(json.loads(proc.stdout)["error"]["code"], -32600)
        self.assertEqual(job.control("status")["state"], "ready")

    def test_invalid_frames_and_requests_do_not_desynchronize_the_stream(self):
        self.start()
        for line, expected in (
            (b"{", -32700),
            (b"\xff", -32700),
            (b'{"id":0,"id":1}', -32700),
            (b"NaN", -32700),
            ([], -32600),
            (None, -32600),
            (b"x" * 70000, -32600),
            ({"id": True, "jsonrpc": "2.0", "method": "ping"}, -32600),
            ({"id": None, "jsonrpc": "2.0", "method": "ping"}, -32600),
            ({"id": 1, "jsonrpc": "2.0", "method": "tools/list", "params": []}, -32602),
        ):
            self.send(line)
            self.assertEqual(self.receive()["error"]["code"], expected)
        self.send(
            {"jsonrpc": "2.0", "id": "rpc-一", "method": "tools/list", "params": {"_meta": MODERN}}
        )
        self.assertEqual(self.receive()["id"], "rpc-一")
        self.rpc("tools/call", {"name": "local_list", "arguments": []}, code=-32602)
        self.rpc("tools/list", {"cursor": "PRIVATE"}, code=-32602)
        self.assertEqual(self.call("local_list")["jobs"], [])


if __name__ == "__main__":
    unittest.main()
