import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from scripts import ft_reserve as reserve
import ft_dynamic as dyn
from ft_public_worker import identity
from scripts import ft_url as cli


class Pool(unittest.TestCase):
    def setUp(self):
        self.b = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for m in [reserve, dyn]:
            self.enterContext(patch.object(m, "B", self.b))
        self.enterContext(patch.object(time, "time", return_value=1798682919))
        self.urls = [
            "https://example.invalid/" + name + ".bin" for name in ("first", "second", "third")
        ]
        self.groups = {"one": [(self.urls[0], 650000000)], "two": [(self.urls[1], 200)]}
        self.ids = list(map(identity, self.urls))

    def test_shared(self):
        reserve.reserve_groups(self.groups, 600000000, 500, 500, 7200)
        a, b, c = self.ids
        one = dyn.Budget(a)
        one.d["active"] = a
        one.spend(3, 5)
        with self.assertRaises(ValueError):
            dyn.Budget(b)
        one.d["active"] = None
        one.spend()
        two = dyn.Budget(b)
        self.assertEqual((two.d["a"], two.d["b"]), (497, 495))
        with self.assertRaises(ValueError):
            dyn.Budget(c)
        with self.assertRaises(ValueError):
            dyn.Budget(a, True)
        with self.assertRaises(FileExistsError):
            reserve.reserve_groups(self.groups, 600000000, 500, 500, 7200)
        with (
            patch.object(time, "time", return_value=1798682919 + 7300),
            self.assertRaises(ValueError),
        ):
            dyn.Budget(b)

    def test_budget(self):
        with self.assertRaises(ValueError):
            reserve.reserve_groups(self.groups, 600000000, 1, 2, 7200)
        self.assertFalse((self.b / "allowance.json").exists())

    def test_legacy_partial(self):
        n = self.ids[0]
        cli.save(
            self.b / (n + ".json"),
            dict(n=n, url=self.urls[0], event="partial", route="direct"),
        )
        with (
            patch.object(cli, "A", self.b),
            patch.object(cli, "rpc") as rpc,
            self.assertRaisesRegex(ValueError, "legacy-direct-paused"),
        ):
            cli.transfer(self.urls[0], None, "auto")
        rpc.assert_not_called()

    def test_empty_after_refusal(self):
        from unittest.mock import Mock
        from ft_public_worker import InputProblem

        reserve.reserve_groups(self.groups, 600000000, 500, 500, 7200)
        cloud = Mock()

        class Missing(Exception):
            response = {"Error": {"Code": "404"}}

        cloud.head_object.side_effect = Missing()
        cloud.create_multipart_upload.return_value = {"UploadId": "owned"}
        cloud.list_parts.side_effect = lambda **kw: dict(Key=kw["Key"], Parts=[], IsTruncated=False)
        cloud.list_multipart_uploads.return_value = {"IsTruncated": False}

        def rpc(host, q):
            if q["op"] == "probe":
                return dict(size=200, space=10**9, tag='"demo"')
            if q["op"] == "space":
                return dict(offset=0, space=10**9)
            return dict(error="ConnectionRefusedError")

        d = dict(n=self.ids[1], url=self.urls[1])
        with (
            patch.object(time, "sleep"),
            self.assertRaisesRegex(InputProblem, "ConnectionRefusedError"),
        ):
            dyn.run(d, lambda e: None, rpc, lambda: (cloud, "bucket"), Missing)
        self.assertNotIn("window", d)
        self.assertIsNone(dyn.Budget(self.ids[0]).d["active"])
        cloud.abort_multipart_upload.assert_called_once()
        cloud.create_multipart_upload.assert_called_once()
