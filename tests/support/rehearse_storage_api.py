"""Exercise the local S3 adapter and SDK under inherited kernel network denial."""

import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        raise SystemExit("provide the directory containing the installed boto3 dependencies")
    sys.path.append(str(Path(sys.argv[1]).resolve()))
    runner = Path(__file__).with_name("run_workflow_isolated.py")
    sys.argv = [str(runner), "support.rehearse_storage_api"]
    runpy.run_path(str(runner), run_name="__main__")
    raise SystemExit("test runner did not terminate")

import boto3
import botocore
from botocore.awsrequest import AWSResponse
from scripts import ft_cleanup as gc
from scripts import ft206_relay as adapter


class Raw:
    def __init__(self, content):
        self.content = content.encode()

    def stream(self, *args, **kwargs):
        yield self.content


class StorageAPI(unittest.TestCase):
    def setUp(self):
        self.bucket = "test-storage"
        endpoint = "https://" + "0" * 32 + ".r2.cloudflarestorage.com"
        self.enterContext(
            patch.dict(
                os.environ,
                FT_STORAGE_ENDPOINT=endpoint,
                FT_STORAGE_BUCKET=self.bucket,
                FT_STORAGE_PIN=hashlib.sha256((endpoint + "/" + self.bucket).encode()).hexdigest(),
                FT_STORAGE_KEY_ID="synthetic",
                FT_STORAGE_SECRET="synthetic",
            )
        )
        client, bucket = adapter.client()
        self.addCleanup(client.close)
        self.assertEqual(bucket, self.bucket)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "allowance.json"
        now = int(time.time())
        gc.save(self.path, dict(start=now, end=now + 1, tier="STANDARD", a=20, b=10, peak=100))
        self.enterContext(patch.object(time, "time", return_value=now))
        self.store = gc.MeteredStore(client, self.path)
        self.key = gc.PREFIX + "a" * 32 + "-0.bin"
        self.pages = []
        self.calls = []
        client.meta.events.register("before-send.s3", self.send)

    def send(self, request, **kw):
        url = urlsplit(request.url)
        self.assertEqual(url.path, "/" + self.bucket)
        self.assertEqual(request.method, "GET")
        self.calls.append(parse_qs(url.query, keep_blank_values=True))
        status, xml = self.pages.pop(0)
        return AWSResponse(request.url, status, {"content-type": "application/xml"}, Raw(xml))

    def page(self, body="", *, upload=False, more=False):
        root, field = (
            ("ListMultipartUploadsResult", "Bucket") if upload else ("ListBucketResult", "Name")
        )
        xml = (
            f'<{root} xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<{field}>{self.bucket}</{field}><Prefix>{gc.PREFIX}</Prefix>"
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{body}</{root}>"
        )
        self.pages.append((200, xml))

    def test_pagination_round_trip_preserves_opaque_markers(self):
        self.page(
            "<KeyCount>0</KeyCount><NextContinuationToken>A+/=</NextContinuationToken>", more=True
        )
        self.page(f"<KeyCount>1</KeyCount><Contents><Key>{self.key}</Key><Size>5</Size></Contents>")
        self.page(
            f"<NextKeyMarker>{self.key}</NextKeyMarker><NextUploadIdMarker>B+/=</NextUploadIdMarker>",
            upload=True,
            more=True,
        )
        self.page(f"<Upload><Key>{self.key}</Key><UploadId>next</UploadId></Upload>", upload=True)
        rows = gc.listing(self.store, self.bucket, gc.PREFIX)
        self.assertEqual(rows[self.key][0]["Size"], 5)
        self.assertEqual(rows[self.key][1]["UploadId"], "next")
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(all(q["prefix"] == [gc.PREFIX] for q in self.calls))
        self.assertEqual(self.calls[1]["continuation-token"], ["A+/="])
        self.assertEqual(self.calls[3]["key-marker"], [self.key])
        self.assertEqual(self.calls[3]["upload-id-marker"], ["B+/="])
        self.assertEqual(json.loads(self.path.read_bytes())["a"], 16)

    def test_server_error_is_charged_once_without_retry(self):
        self.page("<NextContinuationToken>next</NextContinuationToken>", more=True)
        self.pages.append((503, "<Error><Code>SlowDown</Code></Error>"))
        with self.assertRaises(adapter.ClientError):
            gc.listing(self.store, self.bucket, gc.PREFIX)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads(self.path.read_bytes())["a"], 18)

    def test_missing_second_marker_is_not_empty(self):
        self.page()
        self.page(f"<NextKeyMarker>{self.key}</NextKeyMarker>", upload=True, more=True)
        with self.assertRaisesRegex(gc.InputProblem, "inventory-truncated"):
            gc.listing(self.store, self.bucket, gc.PREFIX)
        self.assertEqual(len(self.calls), 2)

    @classmethod
    def tearDownClass(cls):
        print("isolated SDK versions", boto3.__version__, botocore.__version__)
