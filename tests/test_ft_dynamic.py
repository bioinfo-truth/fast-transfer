import io
import hashlib
import json
import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import Mock, patch
from scripts import ft_url as cli
import ft_dynamic as dyn
import ft_public_worker as worker
import ft_window as window


class Dynamic(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for mod, attr in ((cli, "A"), (dyn, "B"), (window, "ROOT")):
            self.enterContext(patch.object(mod, attr, self.base))
        self.url = "https://example.invalid/file.bin"
        self.n = worker.identity(self.url)
        self.enterContext(
            patch.object(worker.shutil, "disk_usage", return_value=Mock(free=64 * 1024**3))
        )

    def test_plan(self):
        for peak in (15000000, 480000000, 10**10):
            spec = dyn.plan(10**12, 2**40, peak)
            self.assertLessEqual(spec["width"] * 2 + 4 * dyn.Mi, peak)
            self.assertGreaterEqual(spec["step"], 5 * dyn.Mi)
            self.assertLessEqual(spec["width"], 4 * spec["step"])
        with self.assertRaises(ValueError):
            dyn.plan(10**9, 1, 10**10)

    def test_budget(self):
        with self.assertRaises(ValueError):
            dyn.Budget(self.n)
        file = self.base / "allowance.json"
        now = time.time()
        file.write_text(
            json.dumps(
                dict(
                    start=now - 1,
                    end=now + 5,
                    tier="STANDARD",
                    jobs=[self.n],
                    peak=50000000,
                    a=1,
                    b=2,
                )
            )
        )
        file.chmod(0o600)
        with self.assertRaises(ValueError):
            dyn.Budget("foreign")
        with self.assertRaises(ValueError):
            dyn.Budget(self.n, owner=True)
        dyn.Budget(self.n).spend(1, 2)
        with self.assertRaises(ValueError):
            dyn.Budget(self.n).spend(1, 0)
        with (
            patch.object(time, "time", return_value=now + 10),
            self.assertRaises(ValueError),
        ):
            dyn.Budget(self.n)

    def test_no_grant(self):
        with patch.object(cli, "rpc") as rpc:
            for mode in ("auto", "relay", "owner"):
                with self.assertRaisesRegex(ValueError, "no-free-allocation"):
                    cli.transfer(self.url, None, mode)
            rpc.assert_not_called()
            self.assertEqual(cli.transfer(self.url, None, "status")["state"], "no-receipt")

    def test_direct_disabled(self):
        with (
            patch.object(cli, "rpc") as rpc,
            self.assertRaisesRegex(ValueError, "direct-disabled"),
        ):
            cli.transfer(self.url, None, "direct")
        rpc.assert_not_called()

    def stream(self, data, tag, span=""):
        r = io.BytesIO(data)
        r.getheader = lambda k, d=None: {
            "ETag": tag,
            "Content-Length": str(len(data)),
            "Accept-Ranges": "bytes",
            "Content-Range": span,
        }.get(k, d)
        return r, Mock(), None

    def test_range_resume(self):
        self.enterContext(patch.object(worker, "CHUNK", 3))
        with (
            patch.object(
                worker,
                "open_public",
                side_effect=[self.stream(b"abcdef", '"a"'), TimeoutError()],
            ),
            self.assertRaises(TimeoutError),
        ):
            worker.read_source(self.url, self.base, None, True)
        self.assertEqual((self.base / "data.part").read_bytes(), b"abc")
        with (
            patch.object(
                worker,
                "open_public",
                return_value=self.stream(b"def", '"b"', "bytes 3-5/6"),
            ),
            self.assertRaisesRegex(ValueError, "source-changed"),
        ):
            worker.read_source(self.url, self.base, None, True)
        with patch.object(
            worker,
            "open_public",
            return_value=self.stream(b"def", '"a"', "bytes 3-5/6"),
        ) as call:
            self.assertEqual(
                worker.read_source(self.url, self.base, None, True)[1],
                hashlib.sha256(b"abcdef").hexdigest(),
            )
            self.assertEqual(call.call_args.kwargs["byte_range"], (3, 5))

    def test_real_sink_reentry_after_lost_get_and_final_receipts(self):
        import os

        for name in ("incoming", "deliveries"):
            (self.base / name).mkdir()
        digest = hashlib.sha256(b"abc").hexdigest()
        meta = dict(size=3, expected=digest, verification="provided")
        request = dict(
            meta=meta,
            url=self.url,
            pos=0,
            op="sink",
            length=3,
            cap="fixture",
            etag="version",
            sha=digest,
        )
        payload = io.BytesIO(b"abc")
        payload.status = 200
        payload.getheader = lambda name: {"ETag": "version", "Content-Length": "3"}[name]
        connection = Mock()
        connection.getresponse.return_value = payload
        with patch.object(window, "endpoint", return_value=(connection, "/fixture")) as get:
            self.assertEqual(window.sink(request, "key", self.n), {"offset": 3})
            self.assertEqual(window.sink(request, "key", self.n), {"offset": 3})
        get.assert_called_once()
        final = dict(meta=meta, url=self.url, pos=3, op="finish")
        with patch.object(os, "link", wraps=os.link) as link:
            receipt = window.sink(final, "key", self.n)
            self.assertEqual(window.sink(final, "key", self.n), receipt)
        link.assert_called_once()
        self.assertEqual(receipt["sha256"], digest)
        delivered = self.base / "deliveries" / ("r2-" + self.n) / "file.bin"
        self.assertEqual(delivered.read_bytes(), b"abc")
        delivered.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "transport-hash"):
            window.sink(final, "key", self.n)

    def test_corrupt_window(self):
        base = self.base / "incoming" / ("r2-" + self.n)
        base.mkdir(parents=True)
        (self.base / "deliveries").mkdir()
        m = dict(size=3, expected=None, verification="transport")
        (base / "data.part").write_bytes(b"bad")
        worker.save(
            base / "windows.json",
            dict(
                meta=m,
                url=self.url,
                offset=3,
                chunks=[[3, hashlib.sha256(b"abc").hexdigest()]],
            ),
        )
        with self.assertRaisesRegex(ValueError, "transport-hash"):
            window.sink(dict(meta=m, url=self.url, pos=3, op="finish"), "x", self.n)
        self.assertFalse(list((self.base / "deliveries").iterdir()))

    def test_pin(self):
        with self.assertRaisesRegex(ValueError, "destination"):
            window.endpoint("https://example.invalid/ft206-validation/test", "test")

    def test_owner_reservation(self):
        import ft_reserve

        with (
            patch.object(ft_reserve, "B", self.base),
            patch.object(time, "time", return_value=1798682919),
        ):
            ft_reserve.reserve([self.url], 500000000, 100, 100, 7200, True)
            self.assertEqual(dyn.Budget(self.n, True).d["peak"], 480000000)
            with self.assertRaises(FileExistsError):
                ft_reserve.reserve([self.url], 500000000, 100, 100, 7200, True)

    def test_reconcile_and_resume(self):
        import ft_reserve

        self.enterContext(patch.object(time, "time", return_value=1798682919))
        with patch.object(ft_reserve, "B", self.base):
            ft_reserve.reserve([self.url], 500000000, 100, 100, 7200, True)
        width = dyn.plan(1, 10**9, 480000000)["width"]
        size = width + 1024

        class Missing(Exception):
            response = {"Error": {"Code": "404"}}

        cloud = Mock()
        store = {}

        def head(**k):
            if not store:
                raise Missing()
            return store

        def create(**k):
            cloud.meta = k["Metadata"]
            return dict(UploadId="id")

        def complete(**k):
            store.update(Metadata=cloud.meta, ContentLength=cloud.length, ETag="tag")
            if cloud.first:
                cloud.first = False
                raise TimeoutError()

        cloud.first = True
        cloud.head_object.side_effect = head
        cloud.create_multipart_upload.side_effect = create
        cloud.complete_multipart_upload.side_effect = complete
        cloud.list_parts.side_effect = lambda **kw: {
            "Key": kw["Key"],
            "UploadId": kw["UploadId"],
            "Parts": [],
            "IsTruncated": False,
        }
        cloud.delete_object.side_effect = lambda **k: store.clear()
        received = []

        def rpc(host, q):
            op = q["op"]
            if op == "probe":
                return dict(size=size, tag='"tag"', space=10**9)
            if op == "space":
                return dict(offset=sum(received), space=10**9)
            if op == "send":
                cloud.length = q["length"]
                return dict(
                    length=cloud.length,
                    sha="a" * 64,
                    parts=[
                        dict(PartNumber=i, ETag='"' + "a" * 32 + '"')
                        for i in range(1, len(q["parts"]) + 1)
                    ],
                )
            if op == "sink":
                received.append(q["length"])
                return dict(offset=sum(received))
            return dict(
                url=self.url, size=size, sha256="b" * 64, windows_sha256=q["windows_sha256"]
            )

        d = dict(n=self.n, url=self.url)
        args = (d, lambda event: None, rpc, lambda: (cloud, "bucket"), Missing)
        with self.assertRaises(TimeoutError):
            dyn.run(*args, owner=True)
        with self.assertRaises(SystemExit):
            dyn.run(*args, cut=True, owner=True)
        dyn.run(*args, owner=True)
        self.assertEqual(received, [width, 1024])
        self.assertEqual(cloud.create_multipart_upload.call_count, 2)
        self.assertEqual(cloud.complete_multipart_upload.call_count, 2)
        self.assertEqual(store, {})
