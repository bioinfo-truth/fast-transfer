"""Private local fixtures only. The adapter never contacts a provider in these tests."""

import base64
import hashlib
import io
import sys
import tempfile
import traceback
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from fast_transfer import local_s3 as s3
from fast_transfer.intake import InputProblem

DATA = b"local-only synthetic file"
HASHES = {"sha256": hashlib.sha256(DATA).hexdigest(), "md5": hashlib.md5(DATA).hexdigest()}
ENTRY = {"name": "sample.dat", "size": len(DATA), "source": {"version": "PRIVATE"}}
TARGET = {"bucket": "fixture-bucket", "key": "study/batch/sample.dat"}
SDK_TARGET = {"Bucket": TARGET["bucket"], "Key": TARGET["key"]}
ENDPOINT = "https://store.example.invalid:9443"
SUCCESS = {"ResponseMetadata": {"HTTPStatusCode": 200}, "ETag": "PRIVATE-opaque-tag"}


class ProviderError(Exception):
    def __init__(self, status, code):
        self.response = {
            "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": "PRIVATE"},
            "Error": {"Code": code, "Message": "PRIVATE"},
        }
        super().__init__("PRIVATE " + ENDPOINT)


def absent():
    return ProviderError(404, "NoSuchKey")


def readback(data=DATA, **fields):
    return {**SUCCESS, "Body": io.BytesIO(data), "ContentLength": len(data), **fields}


def send(client, **changes):
    return s3.upload(io.BytesIO(DATA), ENTRY, HASHES, client=client, **{**TARGET, **changes})


class LocalS3(unittest.TestCase):
    def refused(self, reason, callback, *args, **kwargs):
        with self.assertRaises(InputProblem) as raised:
            callback(*args, **kwargs)
        exc = raised.exception
        self.assertEqual(exc.code, reason)
        log = "".join(traceback.format_exception(exc))
        for secret in ("PRIVATE", ENDPOINT, TARGET["key"]):
            self.assertNotIn(secret, log)

    def test_offline_address_validation_does_not_import_or_connect(self):
        with patch.dict(sys.modules, {"boto3": None, "botocore": None}):
            s3.validate(**TARGET)
            s3.validate("my.bucket", "研究/批次 2/file.bin", ENDPOINT, "auto")
            s3.validate("bucket-name", "a" * 1024, "https://store.example.invalid/", "us-east-1")
            self.refused("s3_sdk_unavailable", send, None)

    def test_invalid_inputs_refused_before_access(self):
        bad = {
            "bucket": ["ab", "a" * 64, "A_BUCKET", "a..b", "192.0.2.1", "name--x-s3", None],
            "key": [
                "",
                "/object",
                "dir/",
                "a//b",
                "a/../b",
                "a/./b",
                "a\\b",
                "\tx",
                "测" * 342,
                None,
            ],
            "endpoint": [
                "",
                "http://store.example.invalid",
                ENDPOINT + "/path",
                ENDPOINT + "?x",
                ENDPOINT + "#x",
                "https://a:b@store.example.invalid",
                "https://x:0",
                "https://x:65536",
                "https://x:",
                "https://x y",
                "https://x\ny",
                23,
            ],
            "region": ["", "bad/region", "invalid region", "a" * 64, False],
        }
        client = Mock()
        for field, values in bad.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.refused("invalid_s3_" + field, send, client, **{field: value})
        self.assertFalse(client.mock_calls)

    def test_size_digest_and_position_checked_before_any_request(self):
        client = Mock()
        src = io.BytesIO(DATA)
        self.refused(
            "s3_single_put_limit",
            s3.upload,
            src,
            dict(ENTRY, size=s3.MAX_PUT_BYTES + 1),
            HASHES,
            client=client,
            **TARGET,
        )
        self.refused(
            "invalid_s3_source",
            s3.upload,
            src,
            ENTRY,
            {"sha256": "invalid"},
            client=client,
            **TARGET,
        )
        src.read(1)
        self.refused("invalid_s3_source", s3.upload, src, ENTRY, HASHES, client=client, **TARGET)
        self.assertFalse(client.mock_calls)

    def test_single_conditional_write_with_checksum_and_full_readback(self):
        remote = readback()
        client = Mock()
        client.get_object.side_effect = [absent(), remote]
        client.put_object.return_value = SUCCESS
        with tempfile.TemporaryFile() as src:
            src.write(DATA)
            src.seek(0)
            result = s3.upload(src, ENTRY, HASHES, client=client, **TARGET)
            self.assertEqual(
                result,
                {
                    "status": "verified",
                    "bytes": len(DATA),
                    "sha256": HASHES["sha256"],
                    "existing": False,
                },
            )
            expected = dict(
                **SDK_TARGET,
                Body=src,
                ContentLength=len(DATA),
                IfNoneMatch="*",
                ChecksumSHA256=base64.b64encode(hashlib.sha256(DATA).digest()).decode(),
            )
            self.assertEqual(
                client.mock_calls,
                [
                    call.get_object(**SDK_TARGET),
                    call.put_object(**expected),
                    call.get_object(**SDK_TARGET),
                ],
            )
            self.assertFalse(src.closed)
        self.assertTrue(remote["Body"].closed)

    def test_identical_object_skips_put_and_reads_bounded_chunks(self):
        data = b"z" * (s3.READ_BLOCK + 100)
        body = Mock(wraps=io.BytesIO(data))
        client = Mock()
        client.get_object.return_value = readback(data, Body=body)
        hashes = {"sha256": hashlib.sha256(data).hexdigest()}
        result = s3.upload(
            io.BytesIO(data), dict(ENTRY, size=len(data)), hashes, client=client, **TARGET
        )
        self.assertIs(result["existing"], True)
        self.assertEqual(client.mock_calls, [call.get_object(**SDK_TARGET)])
        self.assertEqual(body.read.call_args_list, [call(s3.READ_BLOCK), call(101), call(1)])
        body.close.assert_called_once_with()

    def test_existing_mismatch_or_invalid_read_never_overwritten(self):
        for reply, reason in (
            (readback(b"z" * len(DATA)), "s3_object_conflict"),
            (readback(DATA[:-1]), "s3_object_conflict"),
            (readback(DATA[:-1], ContentLength=len(DATA)), "s3_object_conflict"),
            (readback(DATA + b"z", ContentLength=len(DATA)), "s3_object_conflict"),
            (readback(ContentRange="bytes 0-4/5"), "s3_read_failed"),
            (readback(ContentLength=str(len(DATA))), "s3_read_failed"),
            (readback(DeleteMarker=True), "s3_read_failed"),
            (readback(ResponseMetadata={"HTTPStatusCode": 206}), "s3_read_failed"),
        ):
            client = Mock()
            client.get_object.return_value = reply
            self.refused(reason, send, client)
            self.assertTrue(reply["Body"].closed)
            self.assertEqual(client.mock_calls, [call.get_object(**SDK_TARGET)])

    def test_preflight_needs_definite_absence(self):
        for error, reason in (
            (ProviderError(403, "AccessDenied"), "s3_access_denied"),
            (ProviderError(404, "NoSuchBucket"), "s3_read_failed"),
            (ProviderError(500, "NoSuchKey"), "s3_read_failed"),
            (TimeoutError("PRIVATE"), "s3_read_failed"),
        ):
            client = Mock()
            client.get_object.side_effect = error
            self.refused(reason, send, client)
            self.assertEqual(client.mock_calls, [call.get_object(**SDK_TARGET)])

    def test_competing_conditional_writer_requires_a_matching_get(self):
        for data in (DATA, b"different"):
            client = Mock()
            client.get_object.side_effect = [absent(), readback(data)]
            client.put_object.side_effect = ProviderError(412, "PreconditionFailed")
            if data == DATA:
                self.assertTrue(send(client)["existing"])
            else:
                self.refused("s3_object_conflict", send, client)
            self.assertEqual(client.put_object.call_count, 1)
            self.assertEqual(client.get_object.call_count, 2)
            client.delete_object.assert_not_called()

    def test_ambiguous_put_never_replayed_or_automatically_deleted(self):
        for outcome, reason in (
            (TimeoutError("PRIVATE"), "s3_write_unknown"),
            (ProviderError(500, "ServiceError"), "s3_write_unknown"),
            (ProviderError(409, "ConditionalRequestConflict"), "s3_write_conflict"),
            (ProviderError(403, "AccessDenied"), "s3_access_denied"),
            ({}, "s3_write_unknown"),
            (dict(SUCCESS, Error={"Message": "PRIVATE"}), "s3_write_unknown"),
        ):
            client = Mock()
            client.get_object.side_effect = [absent(), readback()]
            client.put_object.side_effect = [outcome]
            self.refused(reason, send, client)
            self.assertEqual(client.get_object.call_count, 1)
            # A separate, explicit invocation sees the now-visible matching object.
            self.assertTrue(send(client)["existing"])
            self.assertEqual(client.put_object.call_count, 1)
            client.delete_object.assert_not_called()

    def test_failed_readback_keeps_remote_object_and_closes_stream(self):
        broken = Mock()
        broken.read.side_effect = OSError("PRIVATE")
        for reply, reason in (
            (readback(b"x" * len(DATA)), "s3_readback_mismatch"),
            (readback(Body=broken), "s3_readback_failed"),
            (absent(), "s3_readback_failed"),
        ):
            client = Mock()
            client.get_object.side_effect = [absent(), reply]
            client.put_object.return_value = SUCCESS
            self.refused(reason, send, client)
            self.assertEqual(client.put_object.call_count, 1)
            client.delete_object.assert_not_called()
        broken.close.assert_called_once_with()

    def test_sdk_configuration_and_independent_transport_write_guard(self):
        client = Mock()
        client.meta.service_model.operation_model.return_value.input_shape.members = {
            "IfNoneMatch": None,
            "ChecksumSHA256": None,
        }
        client.get_object.return_value = readback()
        session = Mock()
        session.return_value.client.return_value = client
        modules = {
            "boto3": SimpleNamespace(session=SimpleNamespace(Session=session)),
            "botocore": SimpleNamespace(),
            "botocore.config": SimpleNamespace(Config=SimpleNamespace),
        }
        with patch.dict(sys.modules, modules):
            self.assertTrue(send(None, endpoint=ENDPOINT, region="auto")["existing"])
            config = session.return_value.client.call_args.kwargs["config"]
            self.assertEqual(config.retries["total_max_attempts"], 1)
            self.assertTrue(config.ignore_configured_endpoint_urls)
            self.assertEqual(config.s3["addressing_style"], "path")
            client.close.assert_called_once_with()
            event, guard = client.meta.events.register_first.call_args.args
            self.assertEqual(event, "before-send.s3")
            request = SimpleNamespace(url=ENDPOINT + "/object", method="PUT", headers={})
            self.refused("s3_write_unknown", guard, request)
            request.headers["If-None-Match"] = b"*"
            guard(request)
            self.refused("s3_write_unknown", guard, request)
            request.method = "GET"
            request.url = "https://another.example.invalid/object"
            self.refused("s3_unexpected_endpoint", guard, request)
            client.meta.service_model.operation_model.return_value.input_shape.members = {}
            self.refused("s3_sdk_unsupported", send, None)
            session.return_value.client.side_effect = RuntimeError("PRIVATE")
            self.refused("s3_client_unavailable", send, None)


if __name__ == "__main__":
    unittest.main()
