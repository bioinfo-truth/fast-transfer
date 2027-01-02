"""Exercise the queue, workers and file receipts together, with in-memory network peers."""

import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scripts import ft_url as cli
import ft_dynamic as dyn
import ft_queue as queue
import ft_reserve as reserve
import ft_window as worker
from ft_public_worker import identity, InputProblem
from test_ft_recovery import Missing, Store


def response(data, **headers):
    body = io.BytesIO(data)
    body.getheader = headers.get
    body.status = 200
    return body


class RelayFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "incoming").mkdir()
        (self.root / "deliveries").mkdir()
        for mod, attr in ((cli, "A"), (dyn, "B"), (reserve, "B"), (worker, "ROOT")):
            self.enterContext(patch.object(mod, attr, self.root))
        self.now = 1798682919
        self.enterContext(patch.object(time, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(time, "sleep"))
        self.enterContext(patch.object(worker, "room", return_value=10**9))
        self.enterContext(patch.object(worker, "open_public", side_effect=self.read))
        self.enterContext(patch.object(worker, "endpoint", side_effect=self.endpoint))
        self.enterContext(patch.object(cli, "rpc", side_effect=self.rpc))
        self.enterContext(patch.object(cli, "inspect_delivery", side_effect=self.inspect))
        self.cloud = Store()
        adapter = Mock(ClientError=Missing)
        adapter.client.return_value = self.cloud, "test"
        self.enterContext(patch.dict(sys.modules, ft206_relay=adapter))
        self.first = "https://example.org/a.gz"
        self.second = "https://example.org/b.bin"
        self.files = {
            self.first: gzip.compress(b"a" * (6 * dyn.Mi), compresslevel=0, mtime=0),
            self.second: b"small",
        }
        self.configure()
        self.parts = {}
        self.interrupt = False
        self.starts = []

    def configure(self):
        reserve.reserve_groups(
            {str(i): [(url, len(data))] for i, (url, data) in enumerate(self.files.items())},
            48 * dyn.Mi,
            1000,
            1000,
            7200,
        )

    def read(self, url, *args, byte_range=None, if_match=None, **kwargs):
        data = self.files[url]
        start, end = byte_range or (0, len(data) - 1)
        headers = {"ETag": '"stable"', "Content-Length": str(end + 1 - start)}
        if byte_range:
            self.assertEqual(if_match, '"stable"')
            headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        if url == self.first and self.interrupt:
            # Drop the connection inside the second part, including all
            # in-part range retries. Keep the published size unchanged.
            self.starts.append(start)
            data = data[: 5 * dyn.Mi + dyn.Mi // 2]
        return response(data[start : end + 1], **headers), Mock(), 0

    def endpoint(self, cap, key):
        conn = Mock()
        if isinstance(cap, list):
            name, index = cap
            self.assertTrue(name.endswith(key))

            def put(method, path, body, headers):
                self.assertEqual(method, "PUT")
                content = body.read()
                self.assertEqual(str(len(content)), headers["Content-Length"])
                tag = '"' + hashlib.md5(content).hexdigest() + '"'
                self.cloud.puts.append((name, index))
                self.parts.setdefault(name, {})[index] = content
                self.cloud.uploads[name][1][index] = dict(
                    PartNumber=index, ETag=tag, Size=len(content)
                )
                conn.getresponse.return_value = response(b"", ETag=tag)

            conn.request.side_effect = put
        else:
            self.assertTrue(cap.endswith(key))
            parts = self.parts[cap]
            data = b"".join(parts[i] for i in sorted(parts))
            conn.getresponse.return_value = response(
                data, ETag=self.cloud.objects[cap]["ETag"], **{"Content-Length": str(len(data))}
            )
        return conn, "/test"

    def rpc(self, role, q):
        # Keep requests separate from the controller's mutable journal.
        q = json.loads(json.dumps(q))
        job = identity(q["url"])
        key = f"dynamic-{job}-{q.get('pos', 0)}.bin"
        if q["op"] in ("probe", "send"):
            self.assertEqual(role, "window")
            if q["op"] == "probe":
                return worker.probe(q["url"], q["expected"])
            return worker.send(q, key)
        self.assertEqual(role, "sink")
        return worker.sink(q, key, job)

    def inspect(self, job, receipt, prefix):
        file = self.root / "deliveries" / (prefix + job) / receipt["url"].split("/")[-1]
        self.assertEqual(file.read_bytes(), self.files[receipt["url"]])
        self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), receipt["sha256"])
        return dict(state="verified")

    def submit(self, url, md5=None):
        return queue.transfer(
            cli, url, hashlib.sha256(self.files[url]).hexdigest(), publisher_md5=md5
        )


class LocalRelay(RelayFixture):
    def test_resume_preserves_first_upload_and_checks_delivery_once(self):
        self.interrupt = True
        md5 = hashlib.md5(self.files[self.first]).hexdigest()
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first, md5.upper())
        self.assertIn(5 * dyn.Mi + dyn.Mi // 2, self.starts)
        key = self.cloud.created[0]
        self.assertEqual(self.cloud.puts, [(key, 1)])
        self.assertEqual(cli.transfer(self.first, None, "status")["verified_bytes"], 0)
        with self.assertRaisesRegex(PermissionError, "retry-pending"):
            self.submit(self.first)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 301
        self.interrupt = False
        with self.assertRaisesRegex(InputProblem, "checksum-conflict"):
            self.submit(self.first, "0" * 32)
        receipt = self.submit(self.first)
        self.assertEqual(receipt["state"], "complete")
        self.assertEqual(receipt["size"], len(self.files[self.first]))
        self.assertEqual(receipt["md5"], md5)
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(self.submit(self.first), receipt)
        self.assertEqual(self.cloud.created.count(key), 1)
        self.assertEqual([i for name, i in self.cloud.puts if name == key], [1, 2])
        self.assertFalse(self.cloud.objects or self.cloud.uploads)
        ledger = json.loads((self.root / "allowance.json").read_bytes())
        self.assertFalse(ledger["retained"] or ledger["active"])

    def test_controller_exit_after_publish_replays_only_receipt(self):
        md5 = hashlib.md5(self.files[self.first]).hexdigest()
        pid = os.fork()
        if pid == 0:
            try:

                def drop_reply(role, q):
                    result = self.rpc(role, q)
                    if q["op"] == "finish":
                        os._exit(72)
                    return result

                with patch.object(cli, "rpc", side_effect=drop_reply):
                    self.submit(self.first, md5)
            finally:
                os._exit(1)
        _, code = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(code), 72)
        job = identity(self.first)
        destination = self.root / "deliveries" / ("r2-" + job) / "a.gz"
        inode = destination.stat().st_ino
        self.assertEqual(cli.transfer(self.first, None, "status")["state"], "window-closed")
        self.assertEqual(self.submit(self.second)["state"], "complete")
        with patch.object(worker, "endpoint") as network, patch.object(os, "link") as publish:
            receipt = self.submit(self.first)
            self.assertEqual(receipt["md5"], md5)
            self.assertTrue(receipt["gzip_verified"])
            self.assertEqual(receipt["state"], "complete")
            self.assertEqual(destination.stat().st_ino, inode)
            network.assert_not_called()
            publish.assert_not_called()

    def test_invalid_publisher_digest_is_rejected_before_network(self):
        with patch.object(cli, "rpc") as rpc:
            with self.assertRaisesRegex(InputProblem, "invalid-md5"):
                self.submit(self.first, "wrong")
            rpc.assert_not_called()

    def test_wrong_publisher_digest_prevents_publication(self):
        with self.assertRaisesRegex(InputProblem, "publisher-md5"):
            self.submit(self.first, "0" * 32)
        self.assertFalse(list((self.root / "deliveries").iterdir()))
        self.assertEqual(cli.transfer(self.first, None, "status")["failure"], "integrity")
        with self.assertRaisesRegex(PermissionError, "publisher-md5"):
            self.submit(self.first)
        self.assertEqual(self.submit(self.second)["state"], "complete")

    def test_gzip_crc_failure_even_when_supplied_hashes_match(self):
        data = bytearray(self.files[self.first])
        data[-8] ^= 1
        self.files[self.first] = bytes(data)
        with self.assertRaisesRegex(InputProblem, "gzip-integrity"):
            self.submit(self.first, hashlib.md5(data).hexdigest())
        self.assertFalse(list((self.root / "deliveries").iterdir()))
        self.assertFalse(self.cloud.objects or self.cloud.uploads)
