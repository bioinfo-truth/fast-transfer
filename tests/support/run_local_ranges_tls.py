"""Standalone acceptance for the HTTPS range client. Run from the repository root.

    env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_local_ranges_tls.py

The test report goes to stderr and a successful evidence summary to stdout.
Requires Linux Landlock ABI 4+, OpenSSL and the regular client disk reserve.
Only the fixture's hostname lookup and TCP port mapping are substituted. The
CLI, HTTPS client, certificate verification, range logic and files are real.
Landlock constrains TCP ports, not IP addresses or the filesystem. A process
audit hook and the fixture route additionally restrict sockets to loopback.
"""

import base64
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

LOOPBACK = "127.0.0.1"
HOST = "ranges.example.invalid"
WRONG = "other.example.invalid"
CHUNK = 65536
DATA = b"".join((f"synthetic block {i}\n".encode() * 4096)[:CHUNK] for i in range(5))
DATA += b"short final block\n"
SHA = hashlib.sha256(DATA).hexdigest()
MD5 = hashlib.md5(DATA, usedforsecurity=False).hexdigest()
TAG = '"version-1"'
STARTS = list(range(0, len(DATA), CHUNK))


def restrict(port):
    """Install before starting any threads. Allow TCP connect only on this port."""

    class Ruleset(ctypes.Structure):
        _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64)]

    class Port(ctypes.Structure):
        _fields_ = [("rights", ctypes.c_uint64), ("port", ctypes.c_uint64)]

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(444, 0, 0, 1) < 4:
        raise SystemExit("landlock_tcp_unavailable")
    attr = Ruleset(0, 3)  # Handle bind and connect. The server is already bound.
    fd = libc.syscall(444, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if fd < 0:
        raise SystemExit("landlock_ruleset_failed")
    try:
        rule = Port(2, port)
        if libc.syscall(445, fd, 2, ctypes.byref(rule), 0) != 0:
            raise SystemExit("landlock_tcp_rule_failed")
        if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(446, fd, 0) != 0:
            raise SystemExit("landlock_tcp_restrict_failed")
    finally:
        os.close(fd)

    def guard(event, args):
        if event == "socket.connect" and args[1] == (LOOPBACK, port):
            return
        if event == "socket.__new__" and args[1:3] == (socket.AF_INET, socket.SOCK_STREAM):
            return
        if event.startswith("socket."):
            raise RuntimeError("unexpected_socket_operation_" + event)

    sys.addaudithook(guard)


def certificate(root):
    openssl = shutil.which("openssl", path=os.defpath)
    if not openssl:
        raise SystemExit("fixture_openssl_unavailable")
    cert = root / "fixture.crt"
    key = root / "fixture.key"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-config",
            "/dev/null",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=" + HOST,
            "-addext",
            "subjectAltName=DNS:" + HOST,
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
            "-addext",
            "subjectKeyIdentifier=hash",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=True,
        timeout=30,
    )
    trust = root / "empty-trust-dir"
    trust.mkdir()
    os.environ.update(SSL_CERT_FILE=str(cert), SSL_CERT_DIR=str(trust))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer's default implementation also performs a reverse DNS lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_port = self.server_address[1]
        self.server_name = HOST
        self.cases = {}
        self.errors = []
        self.evidence = {}

    def get_request(self):
        raw, address = self.socket.accept()
        raw.settimeout(5)
        try:
            connection = self.context.wrap_socket(raw, server_side=True)
            self.evidence["tls"] = connection.version()
            return connection, address
        except BaseException:
            raw.close()
            raise

    def handle_error(self, request, client_address):
        self.errors.append(repr(sys.exc_info()[1]))


class Case:
    def __init__(self, mode):
        self.mode = mode
        self.lock = threading.Lock()
        self.starts = []
        self.times = []
        self.group = threading.Barrier(3, timeout=5)
        self.later_sent = threading.Event()
        self.blocked = threading.Event()
        self.release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, data=b"", *, cut=False, headers=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if data:
            self.wfile.write(data[: len(data) // 2] if cut else data)
            self.wfile.flush()

    def do_HEAD(self):
        case = self.server.cases[self.path]
        if (self.headers.get("Host") != HOST or self.headers.get("Accept-Encoding") != "identity"
                or self.headers.get("Want-Repr-Digest") != "sha-256=10"
                or self.headers.get("Range") or self.headers.get("Authorization")):
            raise AssertionError("unexpected HEAD request")
        case.head_requests = getattr(case,"head_requests",0)+1
        self.send_response(200)
        self.send_header("Content-Length",str(len(DATA)))
        encoded=base64.b64encode(bytes.fromhex(SHA)).decode()
        self.send_header("Repr-Digest", f"sha-256=:{encoded}:")
        self.end_headers()

    def do_GET(self):
        case = self.server.cases[self.path]
        if self.headers.get("Host") != HOST or self.headers.get("Accept-Encoding") != "identity":
            raise AssertionError("unexpected HTTP request headers")
        value = self.headers.get("Range")
        start = None
        if value:
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", value)
            if not match:
                raise AssertionError("invalid Range")
            start, end = map(int, match.groups())
            if start not in STARTS or end != min(start + CHUNK, len(DATA)) - 1:
                raise AssertionError("unexpected range boundaries")
        if self.headers.get("If-Match") != (TAG if start else None):
            raise AssertionError("missing or incorrect validator")
        with case.lock:
            first = start not in case.starts
            case.starts.append(start)
            case.times.append(time.monotonic())
        mode = case.mode
        if start is None:
            return self.reply(200, DATA)
        parallel = mode in ("parallel", "parallel-drop")
        if parallel and first and CHUNK <= start <= 3 * CHUNK:
            case.group.wait()
            if start == CHUNK and not case.later_sent.wait(5):
                raise AssertionError("expected out-of-order delivery")
        if mode == "pause" and start == CHUNK and first:
            case.blocked.set()
            if not case.release.wait(5):
                raise AssertionError("pause not requested")
            return self.reply(429, headers={"Retry-After": "2"})
        if mode in ("backoff", "hold") and start == CHUNK and first:
            return self.reply(429, headers={"Retry-After": "1" if mode == "backoff" else "60"})
        if mode == "precondition" and start:
            return self.reply(412)
        data = DATA[start : end + 1]
        headers = {"Content-Range": f"bytes {start}-{end}/{len(DATA)}", "ETag": TAG}
        if mode == "weak":
            headers["ETag"] = "W/" + TAG
        if mode == "missing":
            del headers["ETag"]
        if mode == "changed" and start == CHUNK:
            headers["ETag"] = '"version-2"'
        if mode == "bad-range" and start == CHUNK:
            headers["Content-Range"] = f"bytes 0-{end}/{len(DATA)}"
        if mode == "corrupt" and start == STARTS[-1]:
            data = b"x" * len(data)
        cut = mode in ("drop", "parallel-drop") and start == 2 * CHUNK and first
        self.reply(206, data, headers=headers, cut=cut)
        if parallel and start == 3 * CHUNK:
            case.later_sent.set()


class Ranges(unittest.TestCase):
    def invoke(self, *args, code=0):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = self.cli.main([*map(str, args), "--json"])
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(result, code, out.getvalue())
        self.assertNotIn("https://", out.getvalue())
        return json.loads(out.getvalue())

    def get(self, mode, *, retries=1, connections=1, submit=False, mirror=False, code=0):
        name = self._testMethodName + "-" + mode
        self.dest = self.root / name
        self.target = self.dest / "data.txt"
        self.case = Case(mode)
        self.server.cases["/" + name] = self.case
        if mirror:
            self.alternative = Case("mirror")
            self.server.cases["/mirror"] = self.alternative
        result = self.invoke(
            "get",
            "https://" + HOST + "/" + name,
            "--name",
            self.target.name,
            "--sha256",
            SHA,
            "--md5",
            MD5,
            "--size",
            len(DATA),
            "--chunk-bytes",
            CHUNK,
            "--connections",
            connections,
            "--retries",
            retries,
            "--timeout",
            12,
            "--yes",
            "-o",
            self.dest,
            *(["--submit-only"] if submit else []),
            *(["--mirror", "https://" + HOST + "/mirror"] if mirror else []),
            code=code,
        )
        self.handle = "@" + result["job_id"]
        self.job = self.jobs.Job(self.dest)
        self.part = self.job.parts / self.target.name
        self.mark = self.job.meta / "range-data.txt.json"
        return result

    def tearDown(self):
        self.assertEqual(self.server.errors, [])

    def done(self, row, *, attempts=1, resumed=0, route="primary"):
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["verified_bytes"], len(DATA))
        stats = row["files"][0]["transfer"]
        self.assertEqual(stats["attempts"], attempts)
        self.assertEqual(stats["resumed_bytes"], resumed)
        self.assertEqual(stats["route"], route)
        self.assertEqual(self.target.read_bytes(), DATA)
        self.assertFalse(self.mark.exists())
        self.assertFalse(self.part.exists())
        before = self.case.starts.copy()
        checked = self.invoke("local", "verify", self.handle)
        self.assertEqual(checked["state"], "complete")
        self.assertEqual(checked["files"][0]["sha256"], SHA)
        self.assertEqual(checked["files"][0]["md5"], MD5)
        self.assertEqual(self.case.starts, before)

    def held(self, offset):
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), DATA[:offset])
        note = self.jobs.read(self.mark)
        self.assertEqual(note["offset"], offset)
        self.assertEqual(note["etag"], TAG)
        self.assertEqual(note["sha256"], hashlib.sha256(DATA[:offset]).hexdigest())

    def test_explicit_head_then_get_by_pinned_job(self):
        case = self.server.cases["/head.txt"] = Case("normal")
        dest = self.root / "head"
        job = self.invoke("get", "https://" + HOST + "/head.txt", "--probe", "--submit-only",
                          "--chunk-bytes", CHUNK, "--connections", 1, "-o", dest)
        self.assertEqual(job["state"],"ready")
        self.assertEqual(case.head_requests,1)
        self.assertEqual(case.starts,[])
        self.assertEqual(self.invoke("run", "@"+job["job_id"])["state"],"complete")
        row = self.invoke("verify",dest)["files"][0]
        self.assertEqual((row["sha256"],row["checksum_origin"]),(SHA,"https_head"))
        self.assertEqual(case.head_requests,1)
        self.assertEqual(case.starts,STARTS)

    def test_hostname_mismatch_fails_tls_verification(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.http.open_public("https://" + WRONG + "/wrong", time.monotonic() + 5)

    def test_three_concurrent_ranges_complete_out_of_order(self):
        self.done(self.get("parallel", connections=3))
        self.assertTrue(self.case.later_sent.is_set())
        self.assertEqual(self.case.starts[0], 0)
        self.assertEqual(sorted(self.case.starts), STARTS)

    def test_parallel_retry_discards_speculative_ranges_beyond_the_gap(self):
        # The fourth block finishes before the second, but the third is truncated.
        # On retry, the already received fourth block cannot be part of the prefix.
        self.done(self.get("parallel-drop", connections=3), attempts=2, resumed=2 * CHUNK)
        self.assertTrue(self.case.later_sent.is_set())
        self.assertEqual([self.case.starts.count(i) for i in STARTS[:4]], [1, 1, 2, 2])
        self.server.evidence["parallel_drop_offsets"] = self.case.starts

    def test_resumed_version_change_rejects_previous_partial(self):
        self.get("drop", retries=0, code=2)
        self.held(2 * CHUNK)
        self.case.mode = "precondition"
        row = self.invoke("local", "retry", self.handle, code=2)
        self.assertEqual(row["files"][0]["reason"], "source_changed")
        self.assertEqual(self.case.starts, STARTS[:3] + [2 * CHUNK])
        self.assertFalse(self.target.exists())
        self.assertFalse(self.part.exists())
        self.assertFalse(self.mark.exists())

    def test_authorized_mirror_restarts_at_zero_after_digest_failure(self):
        self.done(self.get("corrupt", mirror=True), attempts=2, route="mirror-1")
        self.assertEqual(self.case.starts, STARTS)
        self.assertEqual(self.alternative.starts, STARTS)

    def test_dropped_connection_retries_at_confirmed_offset(self):
        self.done(self.get("drop"), attempts=2, resumed=2 * CHUNK)
        self.assertEqual(self.case.starts, STARTS[:3] + STARTS[2:])
        self.server.evidence["single_drop_offsets"] = self.case.starts

    def test_explicit_retry_reopens_durable_checkpoint(self):
        result = self.get("drop", retries=0, code=2)
        self.assertEqual(result["state"], "failed")
        self.held(2 * CHUNK)
        self.assertEqual(self.invoke("local", "status", self.handle)["verified_bytes"], 0)
        with self.part.open("ab") as stream:
            stream.write(b"unconfirmed tail")
        self.done(self.invoke("local", "retry", self.handle), resumed=2 * CHUNK)
        self.assertEqual(self.case.starts, STARTS[:3] + STARTS[2:])

    def test_damaged_prefix_refused_before_contacting_source(self):
        self.get("drop", retries=0, code=2)
        self.held(2 * CHUNK)
        with self.part.open("r+b") as stream:
            stream.write(b"modified")
        row = self.invoke("local", "retry", self.handle, code=2)
        self.assertEqual(row["files"][0]["reason"], "local_partial_changed")
        self.assertEqual(self.case.starts, STARTS[:3])
        self.assertFalse(self.target.exists())
        self.assertFalse(self.part.exists())
        self.assertFalse(self.mark.exists())

    def test_changed_version_bad_range_or_bad_digest_never_published(self):
        for mode, reason in (
            ("precondition", "source_changed"),
            ("changed", "source_changed"),
            ("bad-range", "invalid_range_response"),
            ("corrupt", "source_checksum_mismatch"),
        ):
            with self.subTest(mode=mode):
                row = self.get(mode, code=2)
                self.assertEqual(row["files"][0]["reason"], reason)
                self.assertEqual(self.case.starts, STARTS if mode == "corrupt" else STARTS[:2])
                self.assertFalse(self.target.exists())
                self.assertFalse(self.part.exists())
                self.assertFalse(self.mark.exists())

    def test_weak_or_missing_etag_falls_back_to_verified_full_get(self):
        for mode in ("weak", "missing"):
            with self.subTest(mode=mode):
                self.done(self.get(mode))
                self.assertEqual(self.case.starts, [0, None])

    def test_retry_after_respected_before_resuming(self):
        self.done(self.get("backoff"), attempts=2, resumed=CHUNK)
        self.assertEqual(self.case.starts, STARTS[:2] + STARTS[1:])
        gap = self.case.times[2] - self.case.times[1]
        self.assertGreaterEqual(gap, 1)
        self.server.evidence["retry_after_1s_gap_ms"] = round(gap * 1000)

    def test_long_retry_after_does_not_trigger_early_retry(self):
        result = self.get("hold", retries=3, code=2)
        self.assertEqual(result["files"][0]["reason"], "source_http_status")
        self.assertEqual(self.case.starts, STARTS[:2])
        self.held(CHUNK)

    def test_pause_during_throttle_and_resume_via_job_id(self):
        self.assertEqual(self.get("pause", submit=True)["state"], "ready")
        self.assertFalse(self.case.starts)
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.job.execute, "run")
            try:
                self.assertTrue(self.case.blocked.wait(5))
                status = self.invoke("local", "status", self.handle)
                self.assertEqual((status["state"], status["current_bytes"]), ("running", CHUNK))
                self.assertEqual(self.invoke("local", "pause", self.handle)["state"], "pausing")
            finally:
                self.case.release.set()
            self.assertEqual(worker.result(timeout=6)["state"], "paused")
        self.held(CHUNK)
        self.done(self.invoke("local", "resume", self.handle), resumed=CHUNK)
        self.assertEqual(self.case.starts, STARTS[:2] + STARTS[1:])
        self.server.evidence["resume_offset"] = self.case.starts[2]


def main():
    if not (sys.flags.isolated and sys.flags.no_site):
        raise SystemExit("run with /usr/bin/python3 -ISB in a fresh process")
    os.environ.clear()
    os.umask(0o077)
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory(prefix="ft-ranges-tls-", dir="/tmp") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()
        os.environ.update(
            HOME=str(home),
            XDG_STATE_HOME=str(root / "state"),
            XDG_CONFIG_HOME=str(home / "config"),
            TMPDIR=tmp,
        )
        tempfile.tempdir = tmp
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from fast_transfer import cli, local_jobs, safe_http

        with Server((LOOPBACK, 0), Handler) as server:
            restrict(server.server_port)
            server.context = certificate(root)

            def fixture_address(host):
                if host not in (HOST, WRONG):
                    raise AssertionError("unknown fixture host")
                return [LOOPBACK]

            def connect(address, timeout):
                if address != (LOOPBACK, 443):
                    raise AssertionError("unexpected destination")
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    sock.settimeout(timeout)
                    sock.connect(server.server_address)
                    return sock
                except BaseException:
                    sock.close()
                    raise

            Ranges.root, Ranges.server = root, server
            Ranges.cli, Ranges.jobs, Ranges.http = cli, local_jobs, safe_http
            listener = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            listener.start()
            try:
                with (
                    patch.object(safe_http, "public_addresses", fixture_address),
                    patch.object(socket, "create_connection", connect),
                ):
                    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Ranges)
                    result = unittest.TextTestRunner(verbosity=2).run(suite)
            finally:
                server.shutdown()
                listener.join(5)
            if listener.is_alive() or server.errors or not result.wasSuccessful():
                raise SystemExit(1)
            print(
                json.dumps(
                    {
                        "status": "passed",
                        "tests": result.testsRun,
                        "loopback_only": True,
                        "bytes": len(DATA),
                        "chunk_bytes": CHUNK,
                        "sha256": SHA,
                        **server.evidence,
                    }
                )
            )


if __name__ == "__main__":
    main()
