"""Issue and reject synthetic S3 URLs without real credentials, sockets or external objects."""

import hashlib
import io
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import quote, urlencode

from fast_transfer import local_links as links
from fast_transfer import local_s3
from fast_transfer.intake import InputProblem

DATA = b"already present"
ENTRY = {"name": "sample.dat", "size": len(DATA), "source": {"version": "PRIVATE"}}
HASHES = {"sha256": hashlib.sha256(DATA).hexdigest()}
ORIGIN = "https://store.example.org"
TARGET = {"bucket": "sample-store", "key": "project/试验 + 1/sample.dat", "endpoint": ORIGIN}
ADDRESS = {"Bucket": TARGET["bucket"], "Key": TARGET["key"]}


def synthetic(stamp=None, **changes):
    stamp = stamp or datetime.now(links.UTC)
    fields = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": "PRIVATE/" + stamp.strftime("%Y%m%d") + "/region/s3/aws4_request",
        "X-Amz-Date": stamp.strftime("%Y%m%dT%H%M%SZ"),
        "X-Amz-Expires": "86400",
        "X-Amz-SignedHeaders": "host",
        "X-Amz-Security-Token": "PRIVATE",
        "X-Amz-Signature": "0" * 64,
    }
    fields.update(changes)
    path = "/" + TARGET["bucket"] + "/" + quote(TARGET["key"])
    return ORIGIN + path + "?" + urlencode(fields)


def client_for(data=DATA, **metadata):
    client = Mock()
    client.get_object.return_value = {
        "ResponseMetadata": {"HTTPStatusCode": 200},
        "ContentLength": len(data),
        "Body": io.BytesIO(data),
        **metadata,
    }
    client.generate_presigned_url.return_value = synthetic()
    return client


def issue(client, **args):
    return links.issue(ENTRY, HASHES, client=client, **{**TARGET, **args})


class LocalLinks(unittest.TestCase):
    def refused(self, client, reason, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), self.assertRaises(InputProblem) as raised:
            issue(client, **kwargs)
        self.assertEqual(raised.exception.code, reason)
        self.assertEqual(out.getvalue(), "")
        log = "".join(traceback.format_exception(raised.exception))
        for secret in ("PRIVATE", ORIGIN, "X-Amz-Signature", "X-Amz-Credential"):
            self.assertNotIn(secret, log)

    def test_explicit_public_origin_and_bounded_lifetime(self):
        with (
            patch.object(links, "public_addresses") as dns,
            patch.object(local_s3, "_client") as sdk,
        ):
            for ttl in (1, 604800):
                links.validate(**TARGET, ttl=ttl)
            for ttl in (0, -1, True, 604801, "60", 1.5):
                self.refused(None, "invalid_link_ttl", ttl=ttl)
            self.refused(None, "link_endpoint_required", endpoint=None)
            for host in (
                "127.0.0.1",
                "192.0.2.2",
                "localhost",
                "test.internal",
                "s.local",
                "store.invalid",
                "localhost.localdomain.local",
            ):
                self.refused(None, "invalid_link_endpoint", endpoint="https://" + host)
            for url in (
                "http://store.example.org",
                ORIGIN + "/path",
                ORIGIN + "?secret",
                "https://PRIVATE@store.example.org",
            ):
                self.refused(None, "invalid_s3_endpoint", endpoint=url)
            dns.assert_not_called()
            sdk.assert_not_called()

    def test_non_public_dns_prevents_sdk_access(self):
        error = InputProblem("nonpublic_dns_result")
        with (
            patch.object(links, "public_addresses", side_effect=error) as dns,
            patch.object(local_s3, "_client") as sdk,
        ):
            self.refused(None, "nonpublic_dns_result")
            dns.assert_called_once_with("store.example.org")
            sdk.assert_not_called()

    def test_only_verified_get_then_presign_and_no_log_output(self):
        client = client_for()
        stamp = datetime.now(links.UTC).replace(microsecond=0)
        client.generate_presigned_url.return_value = synthetic(stamp)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            result = issue(client)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(result.pop("url"), client.generate_presigned_url.return_value)
        self.assertEqual(
            result,
            {
                "status": "issued",
                "version_bound": False,
                "expires_at": (stamp + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        self.assertTrue(client.get_object.return_value["Body"].closed)
        self.assertEqual(
            client.mock_calls,
            [
                call.get_object(**ADDRESS),
                call.generate_presigned_url(
                    "get_object", Params=ADDRESS, ExpiresIn=86400, HttpMethod="GET"
                ),
            ],
        )

    def test_specific_version_and_custom_expiry(self):
        version = "version + / one"
        client = client_for(VersionId=version)
        client.generate_presigned_url.return_value = synthetic(
            **{"versionId": version, "X-Amz-Expires": "600"}
        )
        result = issue(client, ttl=600)
        self.assertTrue(result["version_bound"])
        client.generate_presigned_url.assert_called_once_with(
            "get_object", Params=dict(ADDRESS, VersionId=version), ExpiresIn=600, HttpMethod="GET"
        )
        self.refused(client_for(VersionId=version), "invalid_signed_link")
        self.assertFalse(issue(client_for(VersionId="null"))["version_bound"])

    def test_mismatched_or_unavailable_object_never_signed(self):
        for data in (b"", DATA + b"!", b"x" * len(DATA)):
            client = client_for(data)
            self.refused(client, "link_object_mismatch")
            self.assertTrue(client.get_object.return_value["Body"].closed)
            self.assertEqual(client.mock_calls, [call.get_object(**ADDRESS)])
        client = client_for()
        client.get_object.side_effect = OSError(synthetic())
        self.refused(client, "link_object_unavailable")
        client.generate_presigned_url.assert_not_called()
        client.put_object.assert_not_called()

    def test_signing_errors_and_wrong_target_urls_are_redacted(self):
        client = client_for()
        client.generate_presigned_url.side_effect = RuntimeError(synthetic())
        self.refused(client, "link_signing_failed")
        valid = synthetic()
        for bad in (
            valid.replace("https://", "http://"),
            valid.replace("store.example.org", "another.example.org"),
            valid.replace("store.example.org", "store.example.org:9443"),
            valid.replace("store.example.org", "PRIVATE@store.example.org"),
            valid.replace("/sample-store/", "/other/"),
            valid.replace("sample.dat", "other.dat"),
            valid + "#fragment",
            valid + "&foo=example",
            valid + "&X-Amz-Expires=86400",
            synthetic(versionId="another"),
            synthetic(**{"X-Amz-Expires": "86401"}),
            synthetic(**{"X-Amz-SignedHeaders": "host;range"}),
            synthetic(**{"X-Amz-Signature": ""}),
            synthetic(datetime.now(links.UTC) - timedelta(days=2)),
            synthetic(datetime.now(links.UTC) + timedelta(hours=2)),
            ORIGIN + "/unsigned",
            None,
        ):
            client = client_for()
            client.generate_presigned_url.return_value = bad
            self.refused(client, "invalid_signed_link")

    def test_owned_sdk_is_closed_and_transport_is_get_only(self):
        client = client_for()
        with (
            patch.object(links, "public_addresses"),
            patch.object(local_s3, "_client", return_value=client) as sdk,
        ):
            self.assertEqual(issue(None)["status"], "issued")
            sdk.assert_called_once_with(ORIGIN, None, read_only=True)
            client.close.assert_called_once_with()
        guard = local_s3._guard_transport(ORIGIN, read_only=True)
        request = SimpleNamespace(
            url=ORIGIN + "/object", method="GET", headers={"If-None-Match": b"*"}
        )
        guard(request)
        for method in ("PUT", "DELETE", "POST", "HEAD"):
            request.method = method
            with self.assertRaises(InputProblem):
                guard(request)


if __name__ == "__main__":
    unittest.main()
