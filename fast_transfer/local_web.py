"""An opt-in, loopback-only view over the indexed local CLI jobs."""

import errno
import hmac
import signal
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading

from . import local_board, local_control, local_mcp, web_assets
from .intake import InputProblem
from .local_jobs import digest, require
from .sources import write_new

LIMIT = 4096
BODY = {
    "/": ("text/html", web_assets.HTML),
    "/app.css": ("text/css", web_assets.CSS),
    "/app.js": ("application/javascript", web_assets.JS),
}


class Console:
    def __init__(self, jobs, *, control=False, download=False, verify=False):
        try:
            self.rpc = local_mcp.Server(jobs, control=control, download=download, verify=verify)
        except (TypeError, ValueError):
            raise InputProblem("invalid_job_scope") from None
        self.ids = sorted(self.rpc.jobs) or None
        self.actions = [name[6:] for name in self.rpc.tools if name[6:] not in local_mcp.READ]
        self.writing = threading.Lock()
        self.verifications = {}

    def _verification(self, row):
        result = self.verifications.get(row["job_id"])
        if result and result[0] == row.get("attempt"):
            return result[1], result[2]
        return None, None

    def listing(self):
        result = local_control.overview(self.ids, include_attempt=True)
        for row in result["jobs"]:
            verification, _ = self._verification(row)
            row.pop("attempt", None)
            if verification:
                row["verification"] = verification
        result.update(actions=self.actions, version=self.rpc.info["version"])
        return result

    def detail(self, job_id):
        require(
            local_mcp.valid_id(job_id) and (not self.rpc.jobs or job_id in self.rpc.jobs),
            "job_unavailable",
        )
        row = local_control.indexed(job_id).control("status", include_attempt=True)
        # No filesystem path, source URL, manifest text or digest is shown.
        data = local_mcp.snapshot({k: v for k, v in row.items() if k != "files"})
        # Byte counters continuously change while the confirmation dialog is open.
        data["revision"] = digest([job_id, row["state"], row.get("attempt")])
        data["actions"] = [
            local_board.KEYS[key]
            for key in local_board.ACTIONS.get(row["state"], "")
            if local_board.KEYS[key] in self.actions
        ]
        if "verify" in self.actions and row["state"] not in local_control.ACTIVE:
            data["actions"].append("verify")
        data["label"] = row.get("label", row["files"][0]["name"])
        data["attempt"] = row["attempt"]
        verification, failures = self._verification(row)
        if verification:
            data["verification"] = verification
        data["files"] = []
        for item in row["files"]:
            entry = {k: item[k] for k in ("index", "name", "size", "phase")}
            if "reason" in item:
                reason = item["reason"]
                entry["reason"] = reason if reason in local_mcp.FILE_REASONS else "file_failed"
            if "transfer" in item:
                entry["transfer"] = item["transfer"]
            if verification:
                problem = failures.get(item["index"])
                entry["check_phase"] = "failed" if problem else "verified"
                if problem:
                    entry["check_reason"] = problem
            data["files"].append(entry)
        return data

    def apply(self, body):
        require(
            isinstance(body, dict) and body.keys() == {"action", "job_id", "revision", "confirm"},
            "invalid_arguments",
        )
        require(body["confirm"] is True, "confirmation_required")
        action = body["action"]
        require(action in self.actions, "action_not_allowed")
        require(self.writing.acquire(blocking=False), "job_busy")
        try:
            try:
                data = self.detail(body["job_id"])
            except (OSError, ValueError, RecursionError, OverflowError):
                raise InputProblem("job_unavailable", "manual_review") from None
            require(data["revision"] == body["revision"] and action in data["actions"], "stale_job")
            if action == "verify":
                from .local_report import verify

                key = data["job_id"]
                report = verify(local_control.indexed(key))
                summary = {
                    k: report[k]
                    for k in ("state", "completed", "verified_bytes", "failed", "generated_at")
                }
                failures = {
                    r["index"]: r["reason"]
                    if r["reason"] in local_mcp.FILE_REASONS
                    else "file_failed"
                    for r in report["files"]
                    if r["phase"] == "failed"
                }
                self.verifications[key] = (data["attempt"], summary, failures)
                return local_mcp.snapshot(report, failed_only=True)
            return self.rpc.invoke(action, dict(job_id=data["job_id"], confirm=True))
        finally:
            self.writing.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "fast-transfer"
    sys_version = ""
    timeout = 5

    def log_message(self, *args):
        # Even a malformed request line must never reach a terminal or log file.
        pass

    def send_error(self, code, message=None, explain=None):
        self._json({"reason": "invalid_request"}, code)

    def _send(self, body, mime, code=200):
        self.close_connection = True
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'none'; object-src 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, separators=(",", ":")), "application/json", code)

    def _allowed(self, write=False):
        if self.headers.get_all("Host") != [self.server.host]:
            return False
        origin = self.headers.get_all("Origin", [])
        if (origin or write) and origin != [self.server.origin]:
            return False
        return self.headers.get("Sec-Fetch-Site", "same-origin") in ("none", "same-origin")

    def _authorized(self):
        supplied = self.headers.get_all("Authorization", [])
        return (
            len(supplied) == 1
            and supplied[0].isascii()
            and hmac.compare_digest(supplied[0], "Bearer " + self.server.token)
        )

    def do_GET(self):
        if not self._allowed():
            return self._json({"reason": "origin_rejected"}, 403)
        if self.path in BODY:
            mime, body = BODY[self.path]
            return self._send(body, mime)
        if not self._authorized():
            return self._json({"reason": "unauthorized"}, 401)
        try:
            if self.path == "/api/jobs":
                return self._json(self.server.console.listing())
            match = re.fullmatch("/api/jobs/([a-f0-9]{64})", self.path)
            if match:
                return self._json(self.server.console.detail(match[1]))
        except (OSError, ValueError, RecursionError, OverflowError):
            return self._json({"reason": "job_unavailable"}, 404)
        return self._json({"reason": "unknown_resource"}, 404)

    def do_POST(self):
        if not self._allowed(write=True) or not self._authorized():
            return self._json({"reason": "unauthorized"}, 403)
        if self.path != "/api/action":
            return self._json({"reason": "unknown_resource"}, 404)
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get_all("Content-Type") != ["application/json"]
            or "Transfer-Encoding" in self.headers
            or len(lengths) != 1
            or not re.fullmatch("[1-9][0-9]{0,3}", lengths[0])
            or int(lengths[0]) > LIMIT
        ):
            return self._json({"reason": "invalid_request"}, 400)
        try:
            raw = self.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                return self._json({"reason": "invalid_request"}, 400)
            body = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=local_mcp.unique,
                parse_constant=local_mcp.invalid_constant,
            )
            return self._json(self.server.console.apply(body))
        except InputProblem as exc:
            code = (
                exc.code
                if exc.code
                in (
                    local_mcp.ACTION_ERRORS
                    | {
                        "stale_job",
                        "action_not_allowed",
                        "job_unavailable",
                        "confirmation_required",
                        "invalid_arguments",
                        "job_busy",
                    }
                )
                else "operation_failed"
            )
            return self._json({"reason": code}, 409)
        except (OSError, ValueError, RecursionError, OverflowError, TypeError):
            return self._json({"reason": "invalid_request"}, 400)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, console, port=0):
        self.token = secrets.token_urlsafe(32)
        self.console = console
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass


def add_parser(sub, common):
    p = sub.add_parser(
        "web",
        parents=[common],
        help="open a private loopback dashboard",
        description="Serve local jobs only on 127.0.0.1. Keep the access link private.",
    )
    p.add_argument("--port", type=int, default=0, help="local port (default automatic)")
    p.add_argument(
        "--session-file",
        type=Path,
        help="new owner-only file for the private link (required for scripts)",
    )
    p.add_argument(
        "--job",
        action="append",
        default=[],
        metavar="FULL_ID",
        help="limit visibility to this job (repeatable)",
    )
    p.add_argument(
        "--allow-control", action="store_true", help="allow confirmed pause/cancel for --job IDs"
    )
    p.add_argument(
        "--allow-download",
        action="store_true",
        help="allow confirmed run/resume/retry for --job IDs",
    )
    p.add_argument(
        "--allow-verify",
        action="store_true",
        help="allow confirmed offline verification for --job IDs",
    )


def _stop(signum, frame):
    raise KeyboardInterrupt


def _remove_own_session(path, original):
    # Preserve files moved over the name or rewritten in place during service.
    try:
        current = path.lstat()
        if (
            os.path.samestat(original, current)
            and stat.S_ISREG(current.st_mode)
            and current.st_nlink == 1
            and original.st_mtime_ns == current.st_mtime_ns
            and original.st_size == current.st_size
            and original.st_mode == current.st_mode
        ):
            path.unlink()
    except OSError:
        pass


def command(args, display):
    require(0 <= args.port <= 65535, "invalid_web_port")
    require(
        args.session_file or (not display.json and sys.stdout.isatty()), "web_session_file_required"
    )
    console = Console(
        [x.removeprefix("@") for x in args.job],
        control=args.allow_control,
        download=args.allow_download,
        verify=args.allow_verify,
    )
    try:
        listener = LocalServer(console, args.port)
    except OSError as exc:
        reason = "web_port_busy" if exc.errno == errno.EADDRINUSE else "web_loopback_unavailable"
        raise InputProblem(reason, "manual_review") from None
    with listener as server:
        link = server.origin + "/#" + server.token
        session = args.session_file
        identity = None
        if session:
            identity = write_new(session, json.dumps(dict(url=link)) + "\n")
        previous = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGTERM, signal.SIGHUP):
                    previous[signum] = signal.signal(signum, _stop)
            if display.json:
                print(
                    json.dumps(
                        dict(
                            schema_version=1,
                            status="listening",
                            origin=server.origin,
                            actions=console.actions,
                        )
                    ),
                    flush=True,
                )
            else:
                print(
                    display.title("Local Web  /  " + ("SCOPED" if console.actions else "READ ONLY"))
                )
                print("   Private session file saved." if session else "   " + link)
                print(
                    "   Keep the link private. Ctrl+C closes the console and leaves workers running.",
                    flush=True,
                )
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            return 0
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if identity:
                _remove_own_session(session, identity)
    return 0
