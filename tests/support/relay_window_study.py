"""Opt-in, full-size recovery study. Run under run_local_sse.py --relay-study."""

import gzip
import hashlib
import json
import math
import mmap
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from support import local_relay_https as local
from test_ft_relay_delivery import InputProblem, identity, reserve, response, worker

Mi = worker.Mi


class RangeSource(local.Source):
    """Serve the same input and failure offset for every requested geometry."""

    def do_GET(self):
        if self.path == "/b.bin":
            return super().do_GET()
        if (
            self.path != "/a.gz"
            or self.headers.get("Host") != "fixture.invalid"
            or self.headers.get("Authorization")
        ):
            self.send_error(400)
            return
        size = self.server.payload.stat().st_size
        span = self.headers.get("Range")
        tag = self.headers.get("If-Match")
        self.server.log.append((self.path, span, tag))
        start, end = 0, size - 1
        if span:
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", span)
            if not match or tag != '"fixed"':
                self.send_error(412)
                return
            start, end = map(int, match.groups())
            if not 0 <= start <= end < size:
                self.send_error(416)
                return
        self.send_response(206 if span else 200)
        if span:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("ETag", '"fixed"')
        self.send_header("Content-Length", str(end + 1 - start))
        self.send_header("Connection", "close")
        self.end_headers()
        stop = end + 1
        if self.server.fault and span:
            stop = min(stop, self.server.cut)
        try:
            with self.server.payload.open("rb") as src:
                src.seek(start)
                while src.tell() < stop:
                    chunk = src.read(min(Mi, stop - src.tell()))
                    if not chunk:
                        raise RuntimeError("missing fixture bytes")
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # Metadata probes close the full GET after reading headers.
            if span:
                raise


class WindowStudy(local.LocalHTTPS):
    def configure(self):
        self.first, self.second = local.ORIGIN + "/a.gz", local.ORIGIN + "/b.bin"
        self.files = {self.first: self.payload, self.second: b"small"}
        self.enterContext(patch.dict(os.environ, FT_RELAY_WINDOW_MIB=str(self.cap or "")))
        reserve.reserve_groups(
            {"large": [(self.first, len(self.payload))], "peer": [(self.second, 5)]},
            640 * Mi,
            1000,
            1000,
            7200,
        )

    def endpoint(self, cap, key):
        # Spool the fake store one part at a time. Never concatenate a full
        # 256 MiB object in the process heap or use the source as a GET reply.
        if self.job not in key:
            return super().endpoint(cap, key)
        conn = Mock()
        if isinstance(cap, list):
            name, index = cap
            self.assertTrue(name.endswith(key))

            def put(method, path, body, headers):
                self.assertEqual(method, "PUT")
                self.assertNotIn((name, index), self.cloud.puts)
                if name not in self.parts:
                    self.parts[name] = self.enterContext(tempfile.TemporaryFile(dir=self.root))
                spool = self.parts[name]
                md5 = hashlib.md5()
                length = 0
                while block := body.read(Mi):
                    length += len(block)
                    md5.update(block)
                    spool.write(block)
                self.assertEqual(str(length), headers["Content-Length"])
                self.put_bytes += length
                tag = '"' + md5.hexdigest() + '"'
                self.cloud.puts.append((name, index))
                self.cloud.uploads[name][1][index] = dict(PartNumber=index, ETag=tag, Size=length)
                conn.getresponse.return_value = response(b"", ETag=tag)

            conn.request.side_effect = put
        else:
            self.assertTrue(cap.endswith(key))
            spool = self.parts.pop(cap)
            obj = self.cloud.objects[cap]
            self.assertEqual(spool.tell(), obj["ContentLength"])
            spool.seek(0)
            spool.status = 200
            spool.getheader = {"ETag": obj["ETag"], "Content-Length": str(obj["ContentLength"])}.get
            conn.getresponse.return_value = spool
            conn.close.side_effect = spool.close
        return conn, "/study"

    def inspect(self, job, receipt, prefix):
        if job != self.job:
            return super().inspect(job, receipt, prefix)
        file = self.root / "deliveries" / (prefix + job) / "a.gz"
        self.assertEqual(file.stat().st_size, len(self.payload))
        with file.open("rb") as stream:
            self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), self.sha256)
        return dict(state="verified")

    def ledger(self):
        return json.loads((self.root / "allowance.json").read_bytes())

    def measure(self):
        self.job = identity(self.first)
        server = local.SERVER
        server.cut = self.cut
        self.put_bytes = 0
        peaks = {"source-space": 0, "receiver-space": 0}
        read = 0
        original_write = worker.write_chunk
        original_read = worker.SourceWindow.read

        def sample(stream, block, directory, reason):
            original_write(stream, block, directory, reason)
            peaks[reason] = max(peaks[reason], os.fstat(stream.fileno()).st_size)

        def count(source, count):
            nonlocal read
            block = original_read(source, count)
            if source.q["url"] == self.first:
                read += len(block)
            return block

        # Use plain functions rather than recording every MiB in Mock.call_args.
        self.enterContext(patch.object(worker, "write_chunk", sample))
        self.enterContext(patch.object(worker.SourceWindow, "read", count))
        initial = self.ledger()
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first, self.md5)
        paused = self.ledger()
        journal = self.root / (self.job + ".json")
        state = json.loads(journal.read_bytes())
        width, step = state["spec"]["width"], state["spec"]["step"]
        self.assertEqual(width, (self.cap or 256) * Mi)
        self.assertEqual(step, min(width, 64 * Mi))
        pos = self.cut // width * width
        self.assertEqual(state["pos"], pos)
        self.assertIsNone(paused["active"])
        held = paused.get("retained", {}).get(self.job, {}).get("bytes", 0)
        self.assertEqual(held, width if self.cut - pos >= step else 0)
        self.assertEqual(state["retry"]["attempt"], 3)
        self.assertEqual(state["retry"]["category"], "source-truncated")
        self.assertEqual(read, pos + 3 * (self.cut - pos))
        self.assertEqual(self.put_bytes, pos + (self.cut - pos) // step * step)
        if held:
            self.assertEqual(len(self.cloud.uploads), 1)
            self.assertEqual(list(next(iter(self.cloud.uploads.values()))[1]), [1])
        else:
            self.assertFalse(self.cloud.uploads)
            self.assertEqual(len(self.cloud.aborts), 1)
        with patch.object(worker, "write_chunk", original_write):
            self.assertEqual(self.submit(self.second)["state"], "complete")
        peer_done = self.ledger()
        self.now += 301
        server.fault = None
        receipt = self.submit(self.first, self.md5)
        self.assertEqual(receipt["state"], "complete")
        self.assertEqual(receipt["size"], len(self.payload))
        self.assertEqual(receipt["md5"], self.md5)
        self.assertEqual(receipt["sha256"], self.sha256)
        self.assertTrue(receipt["gzip_verified"])
        self.assertFalse(self.cloud.uploads or self.cloud.objects)
        final = self.ledger()
        self.assertIsNone(final["active"])
        self.assertFalse(final.get("retained"))
        self.assertEqual(initial["peak"], final["peak"])
        self.assertEqual(self.put_bytes, len(self.payload))
        self.assertEqual(peaks["source-space"], step)
        self.assertEqual(peaks["receiver-space"], len(self.payload))
        self.assertEqual(read - len(self.payload), 3 * (self.cut - pos))
        windows = json.loads(journal.read_bytes())["windows"]
        self.assertEqual(len(windows), math.ceil(len(self.payload) / width))
        ranges = [span for path, span, _ in server.log if path == "/a.gz" and span]
        self.assertEqual(ranges.count(f"bytes={self.cut}-{pos + width - 1}"), 9)
        self.assertEqual(len(ranges), len(windows) + 12)
        self.assertEqual(
            sum(self.job in name for name in self.cloud.created), len(windows) + int(not held)
        )
        # B has its own file and can consume operations. Exclude those from A.
        costs = {k: initial[k] - paused[k] + peer_done[k] - final[k] for k in ("a", "b")}
        self.assertTrue(all(0 < debit <= initial[k] for k, debit in costs.items()))
        puts = sum(self.job in name for name, _ in self.cloud.puts)
        self.assertEqual(puts, math.ceil(len(self.payload) / step))
        self.assertFalse(any(self.job in name for name in self.parts))
        self.result = dict(
            cut_mib=self.cut // Mi,
            window_mib=width // Mi,
            part_mib=step // Mi,
            verified_at_pause_mib=pos // Mi,
            retained_at_pause_mib=held // Mi,
            reread_mib=(read - len(self.payload)) // Mi,
            source_peak_mib=peaks["source-space"] // Mi,
            windows=len(windows),
            range_gets=len(ranges),
            successful_puts=puts,
            uploaded_bytes=self.put_bytes,
            receiver_peak_bytes=peaks["receiver-space"],
            debits=costs,
        )


def run_study(server, root):
    if shutil.disk_usage(root).free < 6 * 1024**3:
        raise SystemExit("window study requires 6 GiB free including the 5 GiB reserve")
    server.RequestHandlerClass = RangeSource
    server.payload = root / "synthetic.gz"
    with (
        server.payload.open("xb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=0) as zipped,
    ):
        for i in range(257):
            zipped.write(bytes([i % 256]) * Mi)
    server.activate()
    samples = []
    with (
        server.payload.open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as payload,
    ):
        sha = hashlib.sha256(payload).hexdigest()
        md5 = hashlib.md5(payload).hexdigest()
        for cut in (84, 119):
            for cap in (None, 64, 32, 16):
                case = WindowStudy("measure")
                case.payload, case.sha256, case.md5 = payload, sha, md5
                case.cap, case.cut = cap, cut * Mi
                outcome = unittest.TestResult()
                case.run(outcome)
                for _, problem in outcome.errors + outcome.failures:
                    print(problem, file=sys.stderr)
                if not outcome.wasSuccessful() or outcome.skipped or outcome.testsRun != 1:
                    raise SystemExit("incomplete-window-study")
                samples.append(case.result)
        print(
            json.dumps(
                dict(
                    schema="relay-window-study-v1",
                    size=len(payload),
                    sha256=sha,
                    md5=md5,
                    samples=samples,
                ),
                indent=2,
                sort_keys=True,
            )
        )
