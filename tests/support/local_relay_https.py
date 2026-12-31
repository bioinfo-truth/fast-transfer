"""Controlled source on a single guarded loopback TCP port. Run via run_local_sse.py --relay."""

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
        if span and self.server.fault in (403, 412):
            self.send_error(self.server.fault)
            return
        start = 0
        if span:
            if span != f"bytes={CUT}-{len(data) - 1}" or tag != '"fixed"':
                self.send_error(416)
                return
            start = CUT
        self.send_response(206 if span else 200)
        if span:
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(data) - start))
        self.send_header("ETag", '"fixed"')
        self.send_header("Connection", "close")
        self.end_headers()
        stop = CUT if self.server.fault and self.path == "/a.gz" else len(data)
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
            return {"error": exc.code if isinstance(exc, InputProblem) else type(exc).__name__}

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
