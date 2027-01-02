"""Controlled source on a single guarded loopback TCP port. Run via run_local_sse.py --relay."""

from email.utils import formatdate
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from socketserver import TCPServer
import threading
from unittest.mock import patch

from fast_transfer import safe_http
from test_ft_relay_delivery import RelayFixture, cli, dyn, identity, InputProblem, worker

SERVER = None
CUT = 5 * dyn.Mi + dyn.Mi // 2
ORIGIN = "https://fixture.invalid"


class SourceServer(ThreadingHTTPServer):
    def __init__(self, context):
        super().__init__(("127.0.0.1", 0), Source, bind_and_activate=False)
        TCPServer.server_bind(self)
        self.server_port = self.server_address[1]
        self.context = context
        self.thread = None
        self.refusals = 0

    def activate(self):
        self.server_activate()
        self.thread = threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def get_request(self):
        sock, addr = self.socket.accept()
        sock.settimeout(5)
        try:
            return self.context.wrap_socket(sock, server_side=True), addr
        except BaseException:
            sock.close()
            raise

    def finish_fixture(self):
        if self.thread:
            self.shutdown()
            self.thread.join(5)
        self.server_close()


class Source(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        data = self.server.files[ORIGIN + self.path]
        span = self.headers.get("Range")
        tag = self.headers.get("If-Match")
        self.server.log.append((self.path, span, tag))
        if self.headers.get("Host") != "fixture.invalid" or self.headers.get("Authorization"):
            self.send_error(400)
            return
        full_request = sum(path == "/a.gz" and not bounds for path, bounds, _ in self.server.log)
        inject = span if not self.server.fail_full else (
            self.path == "/a.gz" and full_request == self.server.fail_full
        )
        if inject and type(self.server.fault) is int:
            self.send_response(self.server.fault)
            if self.server.retry_after is not None:
                self.send_header("Retry-After", self.server.retry_after)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start = 0
        if span:
            if span != f"bytes={CUT}-{len(data) - 1}" or tag != '"fixed"':
                self.send_error(416)
                return
            start = CUT
        if inject and self.server.fault == "html-body":
            data = b"<!doctype html>" + data[15:]
        self.send_response(206 if span else 200)
        if inject and self.server.fault == "html-type":
            self.send_header("Content-Type", "text/html; charset=utf-8")
        if span:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(data) - start))
        self.send_header("ETag", '"fixed"')
        self.send_header("Connection", "close")
        self.end_headers()
        stop = CUT if self.server.fault and not self.server.fail_full and self.path == "/a.gz" else len(data)
        try:
            self.wfile.write(data[start:stop])
        except (BrokenPipeError, ConnectionResetError):
            # A probe reads headers only.
            pass


class LocalHTTPS(RelayFixture):
    def configure(self):
        self.first, self.second = ORIGIN + "/a.gz", ORIGIN + "/b.bin"
        self.files = dict(zip((self.first, self.second), self.files.values()))
        super().configure()

    def setUp(self):
        super().setUp()
        self.assertIsNotNone(SERVER, "use the guarded loopback runner")
        SERVER.log = []
        SERVER.files = self.files
        SERVER.fault = "truncate"
        SERVER.retry_after = None
        SERVER.fail_full = 0
        self.enterContext(patch.object(worker, "open_public", safe_http.open_public))
        self.enterContext(patch.object(safe_http, "public_addresses", side_effect=self.resolve))
        self.enterContext(patch.object(socket, "create_connection", side_effect=self.connect))

    def resolve(self, host):
        self.assertEqual(host, "fixture.invalid")
        return ["127.0.0.1"]

    def connect(self, address, timeout):
        self.assertEqual(address, ("127.0.0.1", 443))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(SERVER.server_address)
        except ConnectionRefusedError:
            sock.close()
            # The first attempt hits a kernel-bound port before listen().
            if SERVER.thread is None:
                SERVER.refusals += 1
                SERVER.activate()
            raise
        return sock

    def rpc(self, role, request):
        try:
            return super().rpc(role, request)
        except (InputProblem, OSError) as exc:
            return json.loads(json.dumps(worker.error_reply(exc)))

    def test_01_refused_then_short_body_then_recovery(self):
        data = self.files[self.first]
        md5 = hashlib.md5(data).hexdigest()
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first, md5)
        self.assertEqual(SERVER.refusals, 1)
        state = json.loads((self.root / (identity(self.first) + ".json")).read_bytes())
        self.assertEqual(state["history"][0][0], "source-backoff")
        self.assertEqual(state["retry"]["category"], "source-truncated")
        self.assertEqual(state["retry"]["at"], self.now + 300)
        self.assertEqual(state["pos"], 0)
        ranges = [(span, tag) for _, span, tag in SERVER.log if span]
        self.assertEqual(ranges, [(f"bytes={CUT}-{len(data) - 1}", '"fixed"')] * 9)
        key = self.cloud.created[0]
        self.assertEqual(self.cloud.puts, [(key, 1)])
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 301
        SERVER.fault = None
        receipt = self.submit(self.first)
        self.assertEqual(receipt["size"], len(data))
        self.assertEqual(receipt["md5"], md5)
        self.assertEqual(receipt["sha256"], hashlib.sha256(data).hexdigest())
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(self.cloud.created.count(key), 1)
        self.assertEqual([i for name, i in self.cloud.puts if name == key], [1, 2])
        self.assertFalse(self.cloud.uploads or self.cloud.objects)

    def test_html_on_resume_preserves_first_part_and_releases_slot(self):
        self.reject_resume("html-type", "not-file", "integrity")

    def test_html_body_after_successful_probe_aborts_empty_upload(self):
        SERVER.fault = "html-body"
        SERVER.fail_full = 2
        with self.assertRaisesRegex(InputProblem, "not-file"):
            self.submit(self.first)
        self.assertEqual(len(self.cloud.created), 1)
        self.assertFalse(self.cloud.puts or self.cloud.uploads)
        self.assertEqual(self.cloud.aborts, self.cloud.created)
        self.assertEqual(cli.transfer(self.first, None, "status")["failure"], "integrity")
        self.assertEqual(self.submit(self.second)["state"], "complete")
        before = list(SERVER.log)
        with self.assertRaisesRegex(PermissionError, "not-file"):
            self.submit(self.first)
        self.assertEqual(SERVER.log, before)

    def test_range_permission_denied(self):
        self.reject_resume(403, "source_access_denied", "source-denied")

    def test_range_version_changed(self):
        self.reject_resume(412, "source_changed", "integrity")

    def reject_resume(self, status, reason, category):
        SERVER.fault = status
        with self.assertRaisesRegex(InputProblem, reason):
            self.submit(self.first)
        self.assertEqual(cli.transfer(self.first, None, "status")["failure"], category)
        self.assertEqual(len(self.cloud.puts), 1)
        self.assertEqual(len(self.cloud.uploads), 1)
        self.assertEqual(self.submit(self.second)["state"], "complete")

    def test_ignored_range_never_splices_full_response(self):
        self.reject_resume(200, "wrong-range", "integrity")

    def test_unsatisfiable_range_holds_original_session(self):
        self.reject_resume(416, "wrong-range", "integrity")

    def test_missing_source_preserves_part_and_releases_slot(self):
        self.reject_resume(404, "source-http-rejected", "source-http")

    def test_invalid_delay_does_not_leak_or_retry(self):
        SERVER.retry_after = "invalid-DO-NOT-LOG"
        self.reject_resume(503, "source-retry-invalid", "source-http")
        record = (self.root / (identity(self.first) + ".json")).read_text()
        self.assertNotIn("DO-NOT-LOG", record)

    def test_range_service_unavailable_exhausts_bounded_retries(self):
        self.pause_and_resume(503, None, "source-unavailable", 300, 3)

    def test_range_retry_after_date_releases_slot_without_sleeping(self):
        date = formatdate(self.now + 700, usegmt=True)
        self.pause_and_resume(503, date, "source-unavailable", 700, 1)

    def test_range_rate_limit_persists_retry_after_seconds(self):
        self.pause_and_resume(429, "480", "source-throttled", 480, 1)

    def pause_and_resume(self, status, hint, reason, delay, attempts):
        SERVER.fault = status
        SERVER.retry_after = hint
        with self.assertRaisesRegex(InputProblem, reason):
            self.submit(self.first)
        key = self.cloud.created[0]
        self.assertEqual(self.cloud.puts, [(key, 1)])
        self.assertEqual(sum(bool(span) for _, span, _ in SERVER.log), attempts)
        state = cli.transfer(self.first, None, "status")
        self.assertEqual(state["verified_bytes"], 0)
        self.assertEqual(state["failure"], reason)
        self.assertEqual(state["next_retry"], self.now + delay)
        self.assertEqual(state["attempt"], attempts)
        ledger = json.loads((self.root / "allowance.json").read_bytes())
        self.assertIsNone(ledger["active"])
        self.assertEqual(ledger["retained"][identity(self.first)]["bytes"], len(self.files[self.first]))
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += delay - 1
        before = list(SERVER.log)
        with self.assertRaisesRegex(PermissionError, "retry-pending"):
            self.submit(self.first)
        self.assertEqual(SERVER.log, before)
        self.now += 1
        SERVER.fault = None
        data = self.files[self.first]
        receipt = self.submit(self.first)
        self.assertEqual(receipt["sha256"], hashlib.sha256(data).hexdigest())
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(self.cloud.created.count(key), 1)
        self.assertEqual([i for name, i in self.cloud.puts if name == key], [1, 2])
        self.assertFalse(self.cloud.uploads or self.cloud.objects)

    def test_throttled_metadata_probe_never_allocates_storage(self):
        SERVER.fault = 429
        SERVER.fail_full = 1
        SERVER.retry_after = "360"
        with self.assertRaisesRegex(InputProblem, "source-throttled"):
            self.submit(self.first)
        self.assertFalse(self.cloud.created)
        self.assertEqual(cli.transfer(self.first, None, "status")["next_retry"], self.now + 360)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 360
        self.assertEqual(self.submit(self.first)["state"], "complete")

    def test_throttled_first_read_confirms_empty_abort_before_releasing_slot(self):
        SERVER.fault = 429
        SERVER.fail_full = 2
        with self.assertRaisesRegex(InputProblem, "source-throttled"):
            self.submit(self.first)
        self.assertFalse(self.cloud.puts or self.cloud.uploads)
        self.assertEqual(self.cloud.aborts, self.cloud.created)
        self.assertEqual(cli.transfer(self.first, None, "status")["next_retry"], self.now + 300)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 300
        self.assertEqual(self.submit(self.first)["state"], "complete")
