"""Exercise the real local web handler, CLI and jobs with no listening socket."""

import errno
import hashlib
import signal
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from fast_transfer import cli, local_control, local_jobs
from fast_transfer import local_web as web
from fast_transfer.intake import InputProblem

HOST = "127.0.0.1:18765"
ORIGIN = "http://" + HOST
TOKEN = "PRIVATE-session-only"
BODY = b"synthetic local content"
SHA = hashlib.sha256(BODY).hexdigest()
URL = "https://example.invalid/PRIVATE"
JOBS = "/api/jobs"
ACTION = "/api/action"


class Pipe:
    """Minimal stream interface used by BaseHTTPRequestHandler and HTTPResponse."""

    def __init__(self, data):
        self.data = data
        self.out = io.BytesIO()

    def settimeout(self, timeout):
        self.timeout = timeout

    def makefile(self, mode, *args):
        return io.BytesIO(self.data)

    def sendall(self, data):
        self.out.write(data)


class Web(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = {
            "HOME": tmp.name,
            "TMPDIR": tmp.name,
            "XDG_STATE_HOME": str(self.root / "PRIVATE-index"),
        }
        self.background = Mock(side_effect=AssertionError("unexpected download"))
        for context in [
            patch.dict(os.environ, env, clear=True),
            patch(
                "fast_transfer.space.shutil.disk_usage",
                return_value=SimpleNamespace(free=20 * 1024**3),
            ),
            patch(
                "fast_transfer.local_jobs.download_verified",
                side_effect=AssertionError("unexpected download"),
            ),
            patch.object(local_control, "background", self.background),
        ]:
            context.start()
            self.addCleanup(context.stop)
        self.job = self.create_job("PRIVATE-job")
        self.detail = JOBS + "/" + self.job.id
        self.server = SimpleNamespace(
            host=HOST, origin=ORIGIN, token=TOKEN, console=web.Console([])
        )

    def create_job(self, directory):
        entry = {
            "name": "sample.txt",
            "size": len(BODY),
            "url": URL,
            "sha256": SHA,
            "source": {
                "version": "PRIVATE-release",
                "access": "public",
                "record_url": URL,
                "checksum_url": URL,
                "redistribution": {"status": "reviewed", "basis_url": URL, "note": "PRIVATE"},
            },
        }
        path = self.root / directory
        local_jobs.submit_manifest(path, {"schema_version": 1, "files": [entry]}, 4096, 10)
        job = local_jobs.Job(path)
        local_control.register(job)
        return job

    def complete(self):
        path = self.job.root / "sample.txt"
        path.write_bytes(BODY)
        path.chmod(0o600)
        self.assertEqual(self.job.execute("run")["state"], "complete")
        return path

    def check_public(self, text):
        for secret in ("PRIVATE", SHA, URL, str(self.root)):
            self.assertNotIn(secret, text)

    def request(self, path, body=None, *, code=200, headers=None, extra=()):
        method = "GET" if body is None else "POST"
        raw = (
            b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        )
        fields = {"Host": HOST, "Authorization": "Bearer " + TOKEN}
        if method == "POST":
            fields.update(
                {
                    "Origin": ORIGIN,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(raw)),
                }
            )
        fields.update(headers or {})
        lines = [f"{method} {path} HTTP/1.1"]
        lines += [
            f"{key}: {value}" for key, value in (*fields.items(), *extra) if value is not None
        ]
        source = Pipe(("\r\n".join(lines) + "\r\n\r\n").encode() + raw)
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            web.Handler(source, ("127.0.0.1", 12345), self.server)
        self.assertEqual(log.getvalue(), "")
        wire = source.out.getvalue()
        self.check_public(wire.decode())
        with HTTPResponse(Pipe(wire)) as response:
            response.begin()
            data = response.read()
            self.assertEqual(response.status, code, data)
            self.assertEqual(int(response.headers["Content-Length"]), len(data))
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            if path in web.BODY and code == 200:
                mime, content = web.BODY[path]
                self.assertEqual(response.headers.get_content_type(), mime)
                self.assertEqual(data.decode(), content)
                return None
            self.assertEqual(response.headers.get_content_type(), "application/json")
            return json.loads(data)

    def action(self, name, **kwargs):
        revision = self.request(self.detail)["revision"]
        return {
            "job_id": self.job.id,
            "action": name,
            "confirm": True,
            "revision": revision,
            **kwargs,
        }

    def test_only_static_assets_public_and_job_metadata_redacted(self):
        self.complete()
        for path in ("/", "/app.js", "/app.css"):
            self.request(path, headers={"Authorization": None})
        listing = self.request(JOBS)
        self.assertEqual(listing["actions"], [])
        self.assertEqual([row["job_id"] for row in listing["jobs"]], [self.job.id])
        detail = self.request(self.detail)
        self.assertEqual(detail["actions"], [])
        self.assertEqual(detail["state"], "complete")
        self.assertRegex(detail["revision"], "^[0-9a-f]{64}$")
        self.assertEqual(
            detail["files"],
            [{"index": 0, "name": "sample.txt", "phase": "verified", "size": len(BODY)}],
        )
        result = self.request(ACTION, self.action("retry"), code=409)
        self.assertEqual(result, {"reason": "action_not_allowed"})
        self.background.assert_not_called()

    def test_origin_and_bearer_required_before_lookup_or_action(self):
        origin = "https://other.example.invalid"
        with (
            patch.object(self.server.console, "listing") as listing,
            patch.object(self.server.console, "apply") as apply,
        ):
            for field, value, status in [
                ("Host", None, 403),
                ("Host", "example.invalid", 403),
                ("Origin", origin, 403),
                ("Sec-Fetch-Site", "cross-site", 403),
                ("Authorization", None, 401),
                ("Authorization", "Bearer wrong", 401),
            ]:
                self.request(JOBS, headers={field: value}, code=status)
                self.request(ACTION, {}, headers={field: value}, code=403)
            self.request(ACTION, {}, headers={"Origin": None}, code=403)
            self.request(JOBS, extra=[("Host", HOST)], code=403)
            self.request(ACTION, {}, extra=[("Authorization", "Bearer " + TOKEN)], code=403)
            self.request(ACTION, {}, extra=[("Origin", ORIGIN)], code=403)
            self.request(JOBS + "?PRIVATE", code=404)
            listing.assert_not_called()
            apply.assert_not_called()

    def test_scoped_listing_and_actions_never_open_another_job(self):
        other = self.create_job("PRIVATE-other")
        self.server.console = web.Console([self.job.id], control=True)
        with patch.object(local_control, "indexed", wraps=local_control.indexed) as lookup:
            listing = self.request(JOBS)
            self.assertEqual([item["job_id"] for item in listing["jobs"]], [self.job.id])
            self.assertCountEqual(listing["actions"], ["pause", "cancel"])
            self.assertEqual(
                self.request(JOBS + "/" + other.id, code=404)["reason"], "job_unavailable"
            )
            body = self.action("cancel", job_id=other.id)
            self.assertEqual(self.request(ACTION, body, code=409)["reason"], "job_unavailable")
            self.assertTrue(all(c == call(self.job.id) for c in lookup.call_args_list))
        self.assertEqual(other.control("status")["state"], "ready")
        self.assertEqual(self.job.control("status")["state"], "ready")

    def test_confirmation_revision_and_lock_required_before_state_change(self):
        self.server.console = web.Console([self.job.id], control=True)
        cancel = self.action("cancel")
        for extra in (
            {"confirm": False},
            {"confirm": 1},
            {"revision": "old"},
            {"path": "PRIVATE"},
            {"action": "run"},
        ):
            self.request(ACTION, {**cancel, **extra}, code=409)
        with self.server.console.writing:
            self.assertEqual(self.request(ACTION, cancel, code=409)["reason"], "job_busy")
        self.assertEqual(self.request(self.detail)["state"], "ready")
        self.assertEqual(self.request(ACTION, self.action("pause"))["state"], "paused")
        self.assertEqual(self.request(ACTION, cancel, code=409)["reason"], "stale_job")
        self.assertEqual(self.request(ACTION, self.action("cancel"))["state"], "cancelled")
        self.assertEqual(self.request(self.detail)["actions"], [])
        self.background.assert_not_called()

    def test_download_permission_is_separate_and_launches_only_selected_job(self):
        self.server.console = web.Console([self.job.id], download=True)
        self.assertEqual(self.request(self.detail)["actions"], ["run"])
        self.request(ACTION, self.action("cancel"), code=409)
        run = self.action("run")
        self.request(ACTION, {**run, "confirm": False}, code=409)
        self.background.assert_not_called()
        self.background.side_effect = None
        self.background.return_value = {
            "job_id": self.job.id,
            "state": "started",
            "background": True,
        }
        self.assertEqual(self.request(ACTION, run)["state"], "started")
        self.background.assert_called_once()
        job, action = self.background.call_args.args
        self.assertEqual((job.id, action), (self.job.id, "run"))
        self.background.side_effect = InputProblem("PRIVATE")
        self.assertEqual(self.request(ACTION, run, code=409)["reason"], "operation_failed")

    def test_read_only_verify_rehashes_changed_files_without_altering_receipts(self):
        path = self.complete()
        self.server.console = web.Console([self.job.id], verify=True)
        self.assertEqual(self.request(self.detail)["actions"], ["verify"])
        self.assertEqual(self.request(ACTION, self.action("verify"))["state"], "complete")
        path.write_bytes(b"x" * len(BODY))
        result = self.request(ACTION, self.action("verify"))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["files"][0]["reason"], "local_file_conflict")
        detail = self.request(self.detail)
        self.assertEqual(detail["state"], "complete")
        self.assertEqual(detail["files"][0]["phase"], "verified")
        self.assertEqual(detail["files"][0]["check_reason"], "local_file_conflict")
        self.assertEqual(detail["verification"]["failed"], 1)
        self.assertEqual(self.request(JOBS)["jobs"][0]["verification"], detail["verification"])
        self.assertIsNotNone(detail["verification"]["generated_at"])
        path.unlink()
        self.request(ACTION, self.action("verify"))
        self.assertEqual(
            self.request(self.detail)["files"][0]["check_reason"], "local_file_missing"
        )
        path.write_bytes(BODY)
        path.chmod(0o600)
        self.job.execute("retry")
        self.assertNotIn("verification", self.request(self.detail))
        self.background.assert_not_called()

    def test_progress_changes_do_not_block_pause_but_new_attempt_invalidates_it(self):
        self.server.console = web.Console([self.job.id], control=True)
        with local_jobs.directory(self.job.parts) as worker:
            self.assertTrue(local_jobs.acquire(worker))
            with self.job.locked() as row:
                row.update(state="running", active=0, current_bytes=1, attempt=1)
                self.job.checkpoint(row)
            first = self.action("pause")
            with self.job.locked() as row:
                row.update(attempt=2, current_bytes=1)
                self.job.checkpoint(row)
            self.assertEqual(self.request(ACTION, first, code=409)["reason"], "stale_job")
            second = self.action("pause")
            with self.job.locked() as row:
                row["current_bytes"] = 2
                self.job.checkpoint(row)
            self.assertEqual(self.request(ACTION, second)["state"], "pausing")

    def test_completed_retry_cycle_invalidates_older_confirmation(self):
        self.complete()
        self.server.console = web.Console([self.job.id], download=True)
        previous = self.action("retry")
        self.assertEqual(self.job.execute("retry")["state"], "complete")
        self.assertNotEqual(previous["revision"], self.action("retry")["revision"])
        self.assertEqual(self.request(ACTION, previous, code=409)["reason"], "stale_job")
        self.background.assert_not_called()

    def test_unknown_failure_reason_does_not_leave_the_job(self):
        with patch.object(
            local_jobs, "download_verified", side_effect=InputProblem("private_provider")
        ):
            self.assertEqual(self.job.execute("run")["state"], "failed")
        result = self.request(self.detail)
        self.assertEqual(result["files"][0]["reason"], "file_failed")

    def test_replaced_directory_is_unavailable_and_not_redirected(self):
        self.server.console = web.Console([self.job.id], control=True)
        cancel = self.action("cancel")
        self.job.root.rename(self.root / "PRIVATE-moved")
        self.assertEqual(self.request(ACTION, cancel, code=409)["reason"], "job_unavailable")
        other = self.create_job(self.job.root.name)
        self.assertEqual(
            self.request(JOBS)["jobs"], [{"job_id": self.job.id, "state": "unavailable"}]
        )
        self.request(self.detail, code=404)
        self.assertEqual(self.request(ACTION, cancel, code=409)["reason"], "job_unavailable")
        self.assertEqual(other.control("status")["state"], "ready")

    def test_invalid_or_truncated_requests_cannot_reach_an_action(self):
        self.server.console = web.Console([self.job.id], control=True)
        valid = json.dumps(self.action("cancel")).encode()
        with patch.object(self.server.console, "apply") as apply:
            for fields in (
                {"Content-Length": None},
                {"Content-Length": "0"},
                {"Content-Length": str(len(valid) + 1)},
                {"Content-Length": str(web.LIMIT + 1)},
                {"Content-Type": "text/plain"},
                {"Transfer-Encoding": "chunked"},
            ):
                with self.subTest(headers=fields):
                    self.assertEqual(
                        self.request(ACTION, valid, headers=fields, code=400),
                        {"reason": "invalid_request"},
                    )
            self.request(ACTION, valid, extra=[("Content-Length", str(len(valid)))], code=400)
            for data in (
                valid[:-1],
                b'{"confirm":true,"confirm":false}',
                b'{"value":NaN}',
                b"\xff",
            ):
                self.request(ACTION, data, code=400)
            apply.assert_not_called()
        self.assertEqual(self.request(self.detail)["state"], "ready")

    def test_invalid_scope_before_io(self):
        for kwargs in ({"control": True}, {"download": True}, {"verify": True}):
            with self.assertRaisesRegex(InputProblem, "invalid_job_scope"):
                web.Console([], **kwargs)
        for invalid in ("", self.job.id[:12], str(self.root), URL):
            with self.assertRaisesRegex(InputProblem, "invalid_job_scope"):
                web.Console([invalid])

    def command(self, *args, code=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = cli.main(["web", *map(str, args), "--json"])
        self.check_public(output.getvalue() + error.getvalue())
        self.assertEqual(result, code, output.getvalue())
        self.assertEqual(error.getvalue(), "")
        return json.loads(output.getvalue())

    def test_command_requires_session_file_scope_and_legal_port_before_start(self):
        session = self.root / "PRIVATE-session"
        with patch.object(web, "LocalServer") as constructor:
            self.assertEqual(self.command(code=2)["reason"], "web_session_file_required")
            for port in (-1, 65536):
                result = self.command("--port", port, "--session-file", session, code=2)
                self.assertEqual(result["reason"], "invalid_web_port")
            for opts in [
                ("--job", self.job.id[:12]),
                ("--allow-verify",),
                ("--allow-download",),
                ("--allow-control",),
            ]:
                result = self.command("--session-file", session, *opts, code=1)
                self.assertEqual(result["reason"], "invalid_job_scope")
            constructor.assert_not_called()
        self.assertFalse(session.exists())

    def run_session(self, session, *args, replace=False):
        def bind(server, address, handler):
            self.assertEqual(address, ("127.0.0.1", 18765 if args else 0))
            self.assertIs(handler, web.Handler)
            server.server_port = 18765

        def serve(*args, **kwargs):
            self.assertEqual(stat.S_IMODE(session.stat().st_mode), 0o600)
            self.assertEqual(json.loads(session.read_text()), {"url": ORIGIN + "/#" + TOKEN})
            if replace == "same_inode":
                session.write_text("other content")
            elif replace == "terminate":
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            elif replace:
                other = self.root / "other"
                other.write_text("keep")
                other.replace(session)
            raise KeyboardInterrupt

        with (
            patch.object(web.ThreadingHTTPServer, "__init__", autospec=True, side_effect=bind),
            patch.object(web.ThreadingHTTPServer, "server_close"),
            patch.object(web.LocalServer, "serve_forever", side_effect=serve) as serving,
            patch.object(web.secrets, "token_urlsafe", return_value=TOKEN),
        ):
            result = self.command("--session-file", session, *args)
            serving.assert_called_once()
            self.assertEqual(result["status"], "listening")
            self.assertEqual(result["origin"], ORIGIN)
            return result["actions"]

    def test_loopback_only_private_session_cleanup_and_replacement(self):
        session = self.root / "PRIVATE-session"
        self.assertEqual(self.run_session(session), [])
        self.assertFalse(session.exists())
        actions = self.run_session(
            session, "--port", 18765, "--job", "@" + self.job.id, "--allow-control", replace=True
        )
        self.assertCountEqual(actions, ["pause", "cancel"])
        self.assertEqual(session.read_text(), "keep")

    def test_same_inode_rewrite_and_service_termination(self):
        session = self.root / "PRIVATE-session"
        previous = signal.getsignal(signal.SIGTERM)
        self.run_session(session, replace="terminate")
        self.assertFalse(session.exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
        self.run_session(session, replace="same_inode")
        self.assertEqual(session.read_text(), "other content")

    def test_bind_failures_have_distinct_recovery_hints_without_publishing_a_secret(self):
        session = self.root / "PRIVATE-session"
        for code, reason in [
            (errno.EADDRINUSE, "web_port_busy"),
            (errno.EPERM, "web_loopback_unavailable"),
        ]:
            with patch.object(web, "LocalServer", side_effect=OSError(code, "PRIVATE")):
                result = self.command("--session-file", session, code=2)
                self.assertEqual(result["reason"], reason)
                self.assertFalse(session.exists())

    def test_existing_session_file_is_never_overwritten(self):
        session = self.root / "PRIVATE-session"
        session.write_text("keep")
        with patch.object(web, "LocalServer") as server:
            instance = server.return_value.__enter__.return_value
            instance.origin, instance.token = ORIGIN, TOKEN
            self.assertEqual(
                self.command("--session-file", session, code=1)["reason"], "output_exists"
            )
            instance.serve_forever.assert_not_called()
        self.assertEqual(session.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
