"""Offline end-to-end CLI tests. Only the SDK and public DNS boundary are simulated."""

import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qsl, quote, urlencode

from test_local_s3 import SUCCESS, ProviderError, absent, readback

from fast_transfer import cli, local_links

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://store.example.org"
BUCKET = "private-bucket"
PREFIX = "private-project/批次 + 1"
REGION = "region-1"
TARGET = ("--bucket", BUCKET, "--prefix", PREFIX, "--endpoint", ORIGIN, "--region", REGION)
S3 = ("--to", "s3", *TARGET)
APPLY = ("--apply", "--yes")
FIRST, SECOND = b"first", b"second"
FILES = {"one.dat": FIRST, "two.dat": SECOND}
ADDRESSES = [{"Bucket": BUCKET, "Key": PREFIX + "/" + name} for name in FILES]
VERSION = "PRIVATE-version+1/9"


def updated_url(url, **changes):
    path, query = url.split("?", 1)
    return path + "?" + urlencode({**dict(parse_qsl(query)), **changes})


class DeliveryCloud(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.job = self.root / "batch"
        self.output = self.root / "PRIVATE-links.json"
        self.link = ("--to", "link", *TARGET, "--links-out", self.output)
        env = {
            "PATH": os.defpath,
            "HOME": tmp.name,
            "XDG_STATE_HOME": str(self.root / "state"),
            "TMPDIR": tmp.name,
        }
        self.sdk = Mock()
        self.sdk.meta.service_model.operation_model.return_value.input_shape.members = {
            "ChecksumSHA256": None,
            "IfNoneMatch": None,
        }
        self.sdk.put_object.return_value = SUCCESS
        self.session = Mock()
        self.session.return_value.client.return_value = self.sdk
        modules = {
            "boto3": SimpleNamespace(session=SimpleNamespace(Session=self.session)),
            "botocore": SimpleNamespace(),
            "botocore.config": SimpleNamespace(Config=SimpleNamespace),
        }
        # Restore only provider imports. The CLI loads other adapters lazily,
        # and undoing those imports would split module identity across tests.
        for name, module in modules.items():
            if name in sys.modules:
                self.addCleanup(sys.modules.__setitem__, name, sys.modules[name])
            else:
                self.addCleanup(sys.modules.pop, name, None)
            sys.modules[name] = module
        self.dns = Mock()
        for context in [
            patch.dict(os.environ, env, clear=True),
            patch.object(local_links, "public_addresses", self.dns),
            patch(
                "fast_transfer.space.shutil.disk_usage",
                return_value=SimpleNamespace(free=20 * 1024**3),
            ),
            patch(
                "fast_transfer.local_jobs.download_verified",
                side_effect=AssertionError("unexpected download"),
            ),
        ]:
            context.start()
            self.addCleanup(context.stop)

        record = "https://example.invalid/source"
        source = {
            "access": "public",
            "record_url": record,
            "checksum_url": record,
            "version": "v1",
            "redistribution": {"status": "reviewed", "basis_url": record, "note": "fixture"},
        }
        entries = [
            {
                "name": name,
                "size": len(data),
                "source": source,
                "url": record + "/" + name,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for name, data in FILES.items()
        ]
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({"schema_version": 1, "files": entries}))
        row = self.invoke("local", "submit", manifest, "-o", self.job)
        self.handle = "@" + row["job_id"][:12]
        for name, data in FILES.items():
            path = self.job / name
            path.write_bytes(data)
            path.chmod(0o600)
        self.assertEqual(self.invoke("local", "run", self.handle)["state"], "complete")

    def check_public(self, text):
        for secret in (
            "PRIVATE",
            "X-Amz-",
            "versionId",
            "https://",
            "private-project",
            BUCKET,
            str(self.root),
        ):
            self.assertNotIn(secret, text)

    def invoke(self, *args, code=0, human=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main([*map(str, args), *([] if human else ["--json"])])
        self.check_public(out.getvalue() + err.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue() if human else json.loads(out.getvalue())

    def deliver(self, *args, **options):
        return self.invoke("deliver", self.handle, *args, **options)

    def receipts(self):
        for path in (self.job / ".ft").glob("delivery-*.json"):
            self.check_public(path.read_text())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        return self.invoke("local", "deliveries", self.handle)["deliveries"]

    def assert_offline(self):
        self.dns.assert_not_called()
        self.session.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.receipts(), [])

    def test_plan_and_both_consents_before_access(self):
        for options in (S3, self.link):
            plan = self.deliver(*options)
            self.assertEqual(
                (plan["status"], plan["total"], plan["total_bytes"]), ("planned", 2, 11)
            )
            for flag, reason in (
                ("--apply", "delivery_confirmation_required"),
                ("--yes", "apply_required"),
            ):
                self.assertEqual(self.deliver(*options, flag, code=2)["reason"], reason)
        self.assertEqual(plan["ttl"], 86400)
        self.assertIn("--apply --yes", self.deliver(*self.link, human=True))
        self.assert_offline()

    def test_invalid_target_or_incompatible_options_refused_before_access(self):
        other = self.root / "other" / ".ft"
        other.mkdir(parents=True)
        for args, code, reason in [
            (("--to", "s3", "--bucket", BUCKET), 2, "object_target_required"),
            (("--to", "s3", "--bucket", BUCKET, "--prefix", "a/../b"), 1, "invalid_s3_key"),
            ((*S3, "--links-out", self.output), 2, "conflicting_destination_options"),
            (("--to", "link", *TARGET), 2, "links_output_and_endpoint_required"),
            (
                (
                    "--to",
                    "link",
                    "--bucket",
                    BUCKET,
                    "--prefix",
                    PREFIX,
                    "--links-out",
                    self.output,
                ),
                2,
                "links_output_and_endpoint_required",
            ),
            ((*self.link, "--ttl", 604801), 1, "invalid_link_ttl"),
            ((*self.link, "--ttl", 0), 1, "invalid_link_ttl"),
            (
                ("--to", "link", *TARGET, "--links-out", self.job / "links"),
                2,
                "report_output_conflict",
            ),
            (
                ("--to", "link", *TARGET, "--links-out", other / "links"),
                2,
                "report_output_conflict",
            ),
        ]:
            with self.subTest(reason=reason):
                self.assertEqual(self.deliver(*args, *APPLY, code=code)["reason"], reason)
        self.assert_offline()

    def test_modified_last_source_blocks_all_access(self):
        (self.job / "two.dat").write_bytes(b"xxxxxx")
        for options in (S3, self.link):
            self.assertEqual(
                self.deliver(*options, *APPLY, code=2)["reason"], "delivery_source_changed"
            )
        self.assert_offline()

    def test_conditional_upload_then_repeat_with_directory_only_reads(self):
        self.sdk.get_object.side_effect = [
            absent(),
            readback(FIRST),
            readback(SECOND),
            readback(FIRST),
            readback(SECOND),
        ]
        contents = []

        def capture(**options):
            contents.append(options["Body"].read())
            return SUCCESS

        self.sdk.put_object.side_effect = capture
        done = self.deliver(*S3, *APPLY)
        self.assertEqual((done["status"], done["verified"], done["existing"]), ("verified", 2, 1))
        self.assertFalse(done["recipient_confirmed"])
        repeated = self.invoke("deliver", self.job, *S3, *APPLY)
        self.assertEqual(repeated["delivery_id"], done["delivery_id"])
        self.assertEqual(repeated["existing"], 2)
        self.assertEqual([r["delivery_id"] for r in self.receipts()], [done["delivery_id"]])
        self.assertEqual(contents, [FIRST])
        self.sdk.put_object.assert_called_once()
        sent = self.sdk.put_object.call_args.kwargs.copy()
        self.assertTrue(sent.pop("Body").closed)
        self.assertEqual(
            sent,
            dict(
                **ADDRESSES[0],
                IfNoneMatch="*",
                ContentLength=len(FIRST),
                ChecksumSHA256=base64.b64encode(hashlib.sha256(FIRST).digest()).decode(),
            ),
        )
        self.assertEqual(
            self.sdk.get_object.call_args_list, [call(**ADDRESSES[i]) for i in (0, 0, 1, 0, 1)]
        )
        self.assertEqual(self.sdk.close.call_count, 4)
        self.sdk.delete_object.assert_not_called()

    def test_timeout_stops_batch_and_explicit_retry_first_rechecks_destination(self):
        self.sdk.get_object.side_effect = [absent(), readback(FIRST), readback(SECOND)]
        self.sdk.put_object.side_effect = TimeoutError("PRIVATE lost response")
        result = self.deliver(*S3, *APPLY, code=2)
        self.assertEqual(result["status"], "review")
        self.assertEqual(
            result["files"], [{"index": 0, "status": "unknown", "reason": "s3_write_unknown"}]
        )
        self.assertEqual(self.receipts()[0]["status"], "review")
        self.sdk.get_object.assert_called_once_with(**ADDRESSES[0])
        sessions = self.session.call_count
        blocked = self.deliver(*S3, *APPLY, code=2)
        self.assertEqual(blocked["reason"], "delivery_review_required")
        self.assertEqual(self.session.call_count, sessions)
        self.sdk.get_object.assert_called_once_with(**ADDRESSES[0])
        done = self.deliver(*S3, *APPLY, "--after-review", result["delivery_id"])
        self.assertEqual((done["existing"], done["verified"]), (2, 2))
        self.assertEqual(done["review_history"][0]["reason"], "s3_write_unknown")
        self.assertEqual(self.receipts()[0]["status"], "verified")
        self.sdk.put_object.assert_called_once()
        self.sdk.delete_object.assert_not_called()

    def test_existing_conflict_and_concurrent_conditional_writer(self):
        self.sdk.get_object.side_effect = [readback(b"xxxxx"), absent(), readback(SECOND)]
        self.sdk.put_object.side_effect = ProviderError(412, "PreconditionFailed")
        result = self.deliver(*S3, *APPLY, code=2)
        self.assertEqual(
            (result["status"], result["existing"], result["failed"]), ("partial", 1, 1)
        )
        self.assertEqual(result["files"][0]["reason"], "s3_object_conflict")
        self.sdk.put_object.assert_called_once()
        self.assertEqual(self.sdk.put_object.call_args.kwargs["Key"], ADDRESSES[1]["Key"])
        self.sdk.delete_object.assert_not_called()
        self.assertEqual(self.invoke("local", "status", self.handle)["state"], "complete")

    def prepare_links(self, last=SECOND, ttl=600):
        self.sdk.get_object.side_effect = [
            readback(FIRST, VersionId=VERSION),
            readback(last, VersionId="null"),
        ]
        stamp = datetime.now(local_links.UTC).replace(microsecond=0)
        self.expiration = (stamp + timedelta(seconds=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.urls = []
        for i, address in enumerate(ADDRESSES):
            fields = {
                "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
                "X-Amz-Credential": "PRIVATE/"
                + stamp.strftime("%Y%m%d")
                + "/"
                + REGION
                + "/s3/aws4_request",
                "X-Amz-SignedHeaders": "host",
                "X-Amz-Date": stamp.strftime("%Y%m%dT%H%M%SZ"),
                "X-Amz-Security-Token": "PRIVATE-session",
                "X-Amz-Expires": str(ttl),
                "X-Amz-Signature": "0" * 64,
            }
            if i == 0:
                fields["versionId"] = VERSION
            self.urls.append(
                ORIGIN + "/" + BUCKET + "/" + quote(address["Key"]) + "?" + urlencode(fields)
            )
        self.sdk.generate_presigned_url.side_effect = self.urls
        return (*self.link, "--ttl", ttl, *APPLY)

    def test_versioned_and_unversioned_urls_only_in_private_new_file(self):
        args = self.prepare_links()
        result = self.deliver(*args)
        self.assertEqual((result["status"], result["links_written"]), ("links_issued", 2))
        self.assertFalse(result["recipient_confirmed"])
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(self.output.stat().st_nlink, 1)
        private = json.loads(self.output.read_bytes())
        self.assertEqual(private["schema_version"], 1)
        self.assertEqual([item["url"] for item in private["files"]], self.urls)
        for rows in (private["files"], result["files"]):
            self.assertEqual([item["version_bound"] for item in rows], [True, False])
            self.assertEqual([item["expires_at"] for item in rows], [self.expiration] * 2)
        self.assertEqual(
            [r["sha256"] for r in private["files"]],
            [hashlib.sha256(data).hexdigest() for data in FILES.values()],
        )
        self.assertEqual(self.receipts()[0]["status"], "links_issued")
        self.invoke("local", "report", self.handle)
        self.invoke("local", "deliveries", self.handle, human=True)
        self.assertEqual(self.deliver(*args, code=2)["reason"], "report_output_exists")
        self.assertEqual(json.loads(self.output.read_bytes()), private)
        self.assertEqual(self.dns.call_args_list, [call("store.example.org")] * 2)
        self.assertEqual(
            self.sdk.generate_presigned_url.call_args_list,
            [
                call(
                    "get_object",
                    Params=dict(ADDRESSES[0], VersionId=VERSION),
                    ExpiresIn=600,
                    HttpMethod="GET",
                ),
                call("get_object", Params=ADDRESSES[1], ExpiresIn=600, HttpMethod="GET"),
            ],
        )
        self.sdk.put_object.assert_not_called()
        self.sdk.delete_object.assert_not_called()
        for path in self.root.rglob("*"):
            if path.is_file() and path != self.output:
                self.assertNotIn(b"X-Amz-", path.read_bytes())

    def test_expired_first_link_at_publication_holds_entire_batch(self):
        # The first URL was valid when signed. The next object took long enough
        # to verify that the first has expired and the second is still valid.
        args = self.prepare_links()
        now = datetime.now(local_links.UTC).replace(microsecond=0)
        first = now - timedelta(minutes=5)
        self.urls[0] = updated_url(self.urls[0], **{"X-Amz-Date": first.strftime("%Y%m%dT%H%M%SZ")})
        with patch("fast_transfer.local_delivery.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(minutes=5)
            result = self.deliver(*args, code=2)
        self.assertEqual(self.sdk.generate_presigned_url.call_count, 2)
        self.assertEqual(result["reason"], "link_expired_before_publication")
        self.assertEqual((result["status"], result["links_written"]), ("review", 0))
        self.assertEqual(self.receipts()[0]["status"], "review")
        self.assertFalse(self.output.exists())

    def test_wrong_signed_version_time_or_lifetime_is_never_published(self):
        now = datetime.now(local_links.UTC)
        for field, wrong in [
            ("versionId", "PRIVATE-other"),
            ("X-Amz-Date", (now - timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")),
            ("X-Amz-Date", (now + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")),
            ("X-Amz-Expires", "601"),
        ]:
            with self.subTest(field=field):
                args = self.prepare_links()
                self.urls[0] = updated_url(self.urls[0], **{field: wrong})
                result = self.deliver(*args, code=2)
                self.assertEqual(result["files"][0]["reason"], "invalid_signed_link")
                self.assertEqual(result["links_written"], 0)
                self.assertFalse(self.output.exists())
                self.assertEqual(self.receipts()[0]["status"], "partial")

    def test_one_object_mismatch_does_not_publish_partial_links(self):
        args = self.prepare_links(last=b"xxxxxx")
        result = self.deliver(*args, code=2)
        self.assertEqual(result["files"][1]["reason"], "link_object_mismatch")
        self.assertEqual((result["status"], result["links_written"]), ("partial", 0))
        self.assertFalse(self.output.exists())
        self.assertEqual(self.receipts()[0]["status"], "partial")
        self.sdk.generate_presigned_url.assert_called_once()
        self.sdk.put_object.assert_not_called()

    def test_signing_errors_are_redacted_in_text_and_receipts(self):
        args = self.prepare_links()
        self.sdk.generate_presigned_url.side_effect = RuntimeError(self.urls[0])
        self.assertIn("link_signing_failed", self.deliver(*args, code=2, human=True))
        self.assertEqual(self.receipts()[0]["status"], "failed")
        self.assertFalse(self.output.exists())

    def test_concurrent_output_creation_keeps_winner_and_marks_review(self):
        args = self.prepare_links()

        original = os.link

        def publish(temp, path):
            self.output.write_bytes(b"existing")
            return original(temp, path)

        with patch("os.link", side_effect=publish):
            result = self.deliver(*args, code=2)
        self.assertEqual((result["status"], result["reason"]), ("review", "links_output_unknown"))
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.assertEqual(self.receipts()[0]["status"], "review")

    def test_packaged_client_without_optional_sdk(self):
        tool = self.root / "ft"

        def run(*args):
            return subprocess.run(
                [sys.executable, "-ISB", *map(str, args)],
                cwd=self.root,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )

        run(ROOT / "scripts/build-client.py", "--output", tool).check_returncode()
        args = (tool, "deliver", self.handle, *S3, "--json")
        plan = run(*args)
        plan.check_returncode()
        self.assertEqual(json.loads(plan.stdout)["status"], "planned")
        result = run(*args, *APPLY)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "")
        self.check_public(result.stdout)
        response = json.loads(result.stdout)
        self.assertEqual(response["status"], "failed")
        self.assertEqual(response["files"][0]["reason"], "s3_sdk_unavailable")


if __name__ == "__main__":
    unittest.main()
