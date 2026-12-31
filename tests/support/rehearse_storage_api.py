"""Exercise the local S3 adapter and SDK under inherited kernel network denial."""

from datetime import datetime, timezone
from email.utils import formatdate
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
        self.object_calls = []
        client.meta.events.register("before-send.s3", self.send)

    def send(self, request, **kw):
        url = urlsplit(request.url)
        if url.path != "/" + self.bucket:
            self.assertEqual(url.path, f"/{self.bucket}/{self.key}")
            query = parse_qs(url.query, keep_blank_values=True)
            self.object_calls.append((request.method, query, request.headers.get("If-Match")))
            method, status, headers, xml = self.pages.pop(0)
            self.assertEqual(request.method, method)
            return AWSResponse(request.url, status, headers, Raw(xml))
        self.assertEqual(request.method, "GET")
        self.calls.append(parse_qs(url.query, keep_blank_values=True))
        status, xml = self.pages.pop(0)
        return AWSResponse(request.url, status, {"content-type": "application/xml"}, Raw(xml))

    def page(self, body="", *, upload=False, more=False, prefix=gc.PREFIX):
        root, field = (
            ("ListMultipartUploadsResult", "Bucket") if upload else ("ListBucketResult", "Name")
        )
        xml = (
            f'<{root} xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<{field}>{self.bucket}</{field}><Prefix>{prefix}</Prefix>"
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{body}</{root}>"
        )
        self.pages.append((200, xml))

    def object_pages(self, recent=False):
        written = time.time() - 2 * gc.DAY
        stamp = datetime.fromtimestamp(written, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.321Z")
        self.page(
            f"<Contents><Key>{self.key}</Key><LastModified>{stamp}</LastModified>"
            '<Size>5</Size><ETag>"same"</ETag></Contents>',
            prefix=self.key,
        )
        self.page(upload=True, prefix=self.key)
        headers = {
            "last-modified": formatdate(time.time() if recent else written, usegmt=True),
            "content-length": "5",
            "etag": '"same"',
            "x-amz-meta-session": "a" * 32,
        }
        self.pages.append(("HEAD", 200, headers, ""))

    def cleanup(self, journal=None):
        window = dict(nonce="a" * 32, length=5, upload="u", etag='"same"')
        return gc.reconcile(
            self.store,
            self.bucket,
            self.key,
            journal["window"] if journal else window,
            time.time(),
            gc.DAY,
            journal=journal,
        )

    def test_equal_etag_recent_head_blocks_delete(self):
        self.object_pages(recent=True)
        self.assertEqual(self.cleanup(), "young")
        self.assertEqual(self.object_calls, [("HEAD", {}, None)])
        self.assertFalse(self.pages)

    def test_conditional_delete_with_subsecond_listing_and_postcheck(self):
        self.object_pages()
        self.pages.append(("DELETE", 204, {}, ""))
        self.page(prefix=self.key)
        self.page(upload=True, prefix=self.key)
        self.assertEqual(self.cleanup(), "deleted")
        self.assertEqual(self.object_calls, [("HEAD", {}, None), ("DELETE", {}, b'"same"')])
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.pages)
        grant = json.loads(self.path.read_bytes())
        self.assertEqual((grant["a"], grant["b"]), (16, 9))

    def test_alias_multipart_cleanup_cancels_only_original_id(self):
        original, alias = "a+/=X", "listed+/=Y"
        written = time.time() - 2 * gc.DAY
        stamp = datetime.fromtimestamp(written, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        journal = dict(
            window=dict(nonce="a" * 32, upload=original),
            pos=0,
            spec=dict(step=5, width=5),
            meta=dict(size=5),
            history=[["create-intent", written - 1], ["upload-open", written + 1]],
        )
        self.page(prefix=self.key)
        self.page(
            f"<Upload><Key>{self.key}</Key><UploadId>{alias}</UploadId>"
            f"<StorageClass>STANDARD</StorageClass><Initiated>{stamp}</Initiated></Upload>",
            upload=True,
            prefix=self.key,
        )
        for handle in (original, alias, original):
            xml = (
                f"<ListPartsResult><Bucket>{self.bucket}</Bucket><Key>{self.key}</Key>"
                f"<UploadId>{handle}</UploadId><IsTruncated>false</IsTruncated>"
                f"<Part><PartNumber>1</PartNumber><LastModified>{stamp}</LastModified>"
                f'<ETag>"{"a" * 32}"</ETag><Size>5</Size></Part></ListPartsResult>'
            )
            self.pages.append(("GET", 200, {"content-type": "application/xml"}, xml))
        self.pages.append(("DELETE", 204, {}, ""))
        self.page(prefix=self.key)
        self.page(upload=True, prefix=self.key)
        self.assertEqual(self.cleanup(journal), "aborted")
        self.assertEqual(
            [(op, q.get("uploadId")) for op, q, _ in self.object_calls],
            [("GET", [original]), ("GET", [alias]), ("GET", [original]), ("DELETE", [original])],
        )
        self.assertFalse(self.pages)
        self.assertEqual(json.loads(self.path.read_bytes())["a"], 13)

    def test_two_round_lifecycle_evidence_with_real_sdk_response_parsing(self):
        import ft_lifecycle_audit as audit

        start = int(time.time())
        run = "c" * 32
        plan = dict(bucket=self.bucket, run=run, samples={})
        for role, prefix in zip(audit.ROLES, (gc.PREFIX, "old/", "outside/")):
            plan["samples"][role] = dict(
                prefix=prefix,
                rule=None if role == "control" else role,
                upload_id=role + "+/=",
                object_etag='"object"',
                part_etag='"part"',
            )
        current = start
        timestamp = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        deadline = formatdate(start + audit.INTERVAL, usegmt=True)
        calls = []

        def respond(request, **kwargs):
            url = urlsplit(request.url)
            query = parse_qs(url.query, keep_blank_values=True)
            base = "/" + self.bucket
            prefix = (
                query["prefix"][0]
                if url.path == base
                else url.path[len(base) + 1 :].rsplit("/", 1)[0] + "/"
            )
            role = next(
                role
                for role, sample in plan["samples"].items()
                if prefix == sample["prefix"] + "lifecycle-probe-" + run + "/"
            )
            present = current == start or role == "control"
            uid = plan["samples"][role]["upload_id"]
            calls.append((role, request.method))
            headers = {"date": formatdate(current, usegmt=True), "content-type": "application/xml"}
            status, body = 200, ""
            if url.path == base:
                self.assertEqual(request.method, "GET")
                if "uploads" in query:
                    self.page(
                        f"<Upload><Key>{prefix}multipart</Key><UploadId>{uid}</UploadId>"
                        f"<StorageClass>STANDARD</StorageClass><Initiated>{timestamp}</Initiated></Upload>"
                        if present
                        else "",
                        upload=True,
                        prefix=prefix,
                    )
                else:
                    self.page(
                        f'<Contents><Key>{prefix}object</Key><ETag>"object"</ETag>'
                        f"<Size>1</Size><LastModified>{timestamp}</LastModified></Contents>"
                        if present
                        else "",
                        prefix=prefix,
                    )
                status, body = self.pages.pop()
            elif request.method == "HEAD":
                self.assertEqual(url.path, base + "/" + prefix + "object")
                if present:
                    headers.update(
                        {
                            "etag": '"object"',
                            "content-length": "1",
                            "x-amz-meta-probe": run,
                            "last-modified": formatdate(start, usegmt=True),
                        }
                    )
                    if role != "control":
                        headers["x-amz-expiration"] = f'expiry-date="{deadline}", rule-id="{role}"'
                else:
                    status = 404
            else:
                self.assertEqual(url.path, base + "/" + prefix + "multipart")
                self.assertEqual(request.method, "GET")
                self.assertEqual(query["uploadId"], [uid])
                if present:
                    body = (
                        f"<ListPartsResult><Key>{prefix}multipart</Key><UploadId>{uid}</UploadId>"
                        f"<IsTruncated>false</IsTruncated><Part><PartNumber>1</PartNumber>"
                        f'<LastModified>{timestamp}</LastModified><Size>1</Size><ETag>"part"</ETag>'
                        "</Part></ListPartsResult>"
                    )
                else:
                    status, body = 404, "<Error><Code>NoSuchUpload</Code></Error>"
            return AWSResponse(request.url, status, headers, Raw(body))

        client = self.store.store
        client.meta.events.unregister("before-send.s3", self.send)
        client.meta.events.register("before-send.s3", respond)
        balance = {"a": 18, "b": 6}

        def charge(**cost):
            for name, n in cost.items():
                balance[name] -= n
                self.assertGreaterEqual(balance[name], 0)
            return True

        args = dict(approved_sha256=audit.digest(plan), charge=charge)
        earlier = audit.observe(client, self.bucket, plan, **args)
        current = earlier["check_after"]
        later = audit.observe(
            client,
            self.bucket,
            plan,
            **args,
            baseline=earlier,
            baseline_sha256=audit.digest(earlier),
        )
        self.assertEqual(later["state"], "absence-observed")
        self.assertFalse(later["natural_expiry_verified"])
        self.assertEqual(len(calls), 24)
        self.assertEqual(balance, {"a": 0, "b": 0})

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
