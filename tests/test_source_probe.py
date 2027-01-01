"""Synthetic HEAD responses and CLI replay. Never access an external source."""

import base64
import contextlib
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli, safe_http, source_probe
from fast_transfer.intake import InputProblem


SOURCE = "https://data.example.invalid/example.txt"
BODY = b"local synthetic file\n"
SHA = hashlib.sha256(BODY).hexdigest()
ENC = base64.b64encode(bytes.fromhex(SHA)).decode()
HEADER = f"sha-256=:{ENC}:"


def fields(*pairs):
    result = Message()
    for key, value in pairs:
        result[key] = value
    return result


def response(status=200, *extras):
    obj = MagicMock(status=status, headers=fields(*extras))
    obj.read.side_effect = AssertionError("HEAD must not read a file")
    obj.getheader = obj.headers.get
    return obj


class Probe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prod = []
        self.dns = self._patch(
            patch.object(safe_http, "public_addresses", return_value=["1.1.1.1"])
        )
        self.conn = self._patch(
            patch.object(safe_http, "PinnedHTTPSConnection", side_effect=self.connect)
        )
        self._patch(patch.dict(os.environ, HOME=tmp.name, XDG_STATE_HOME=str(self.root / "state")))
        self._patch(
            patch("socket.create_connection", side_effect=AssertionError("unexpected network"))
        )

    def _patch(self, guard):
        obj = guard.start()
        self.addCleanup(guard.stop)
        return obj

    def connect(self, *args):
        obj = MagicMock()
        obj.getresponse.return_value = self.replies.pop(0)
        self.prod.append(obj)
        return obj

    def call(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main([*map(str, args), "--json"]), code, out.getvalue()[:350])
        return json.loads(out.getvalue())

    def test_full_checksum_over_pinned_redirect_can_be_replayed_offline(self):
        first = response(302, ("Location", "https://mirror.example.invalid/public"))
        last = response(
            200, ("Content-Length", str(len(BODY))), ("Repr-Digest", "sha-512=:YQ==:, " + HEADER)
        )
        self.replies = [first, last]
        saved = self.root / "plan.json"
        plan = self.call("plan", SOURCE, "--probe", "-o", saved)
        self.assertEqual(plan["origin"], "head")
        item = plan["manifest"]["files"][0]
        self.assertEqual((item["url"], item["sha256"], item["size"]), (SOURCE, SHA, len(BODY)))
        self.assertEqual(item["source"]["checksum_origin"], "https_head")
        self.assertEqual(
            [c.args[0] for c in self.dns.call_args_list],
            ["data.example.invalid", "mirror.example.invalid"],
        )
        for index, reply in enumerate((first, last)):
            conn = self.prod[index]
            self.assertEqual(
                conn.request.call_args.args, ("HEAD", ["/example.txt", "/public"][index])
            )
            self.assertEqual(
                set(conn.request.call_args.kwargs["headers"]),
                {"User-Agent", "Accept-Encoding", "Want-Repr-Digest"},
            )
            reply.read.assert_not_called()
            reply.close.assert_called_once()
            conn.close.assert_called_once()
        dest = self.root / "out"
        self.call("get", saved, "--submit-only", "-o", dest)
        file = dest / "example.txt"
        file.write_bytes(BODY)
        file.chmod(0o600)
        self.assertEqual(self.call("run", dest)["state"], "complete")
        self.assertEqual(self.call("verify", dest)["files"][0]["checksum_origin"], "https_head")
        self.assertEqual(self.conn.call_count, 2)

    def test_request_is_opt_in_and_container_friendly(self):
        self.call("plan", SOURCE, code=2)
        for value in ("SRR0001", "catalog:test", "manifest:file"):
            self.assertEqual(
                self.call("plan", value, "--probe", code=1)["reason"], "invalid_source_options"
            )
        self.call("plan", SOURCE + "?credential=secret", "--probe", code=1)
        self.call("plan", SOURCE, "--probe", "--size", "-1", code=1)
        self.call("plan", SOURCE, "--probe", "--sha256", "bogus", code=1)
        self.dns.assert_not_called()
        self.conn.assert_not_called()

    def test_partial_metadata_preserves_provided_values(self):
        self.replies = [
            response(200, ("Content-Length", "21"), ("ETag", '"' + SHA + '"')),
            response(200, ("Repr-Digest", HEADER)),
            response(200, ("Content-Length", "21"), ("Content-Digest", HEADER)),
        ]
        plan = self.call("plan", SOURCE, "--probe", "--sha256", SHA.upper())
        item = plan["manifest"]["files"][0]
        self.assertEqual(
            (item["sha256"], item["source"]["checksum_origin"]), (SHA.upper(), "provided")
        )
        self.assertEqual(self.call("plan", SOURCE, "--probe", "--size", "21")["status"], "ready")
        unverified = self.call("plan", SOURCE, "--probe", code=2)
        self.assertEqual(unverified["issues"], [{"index": 0, "reason": "source_checksum_required"}])

    def test_reject_conflicting_evidence_before_directory_creation(self):
        for key, bad in [("--size", "14"), ("--sha256", "0" * 64)]:
            self.replies = [response(200, ("Content-Length", "21"), ("Repr-Digest", HEADER))]
            dest = self.root / "batch"
            result = self.call(
                "get", SOURCE, "--probe", key, bad, "--submit-only", "-o", dest, code=2
            )
            self.assertEqual(result["reason"], "head_metadata_conflict")
            self.assertFalse(dest.exists())

    def test_never_follow_private_or_credentialed_redirects(self):
        for destination in (
            "https://127.0.0.1/a",
            "https://storage.invalid/file?key=SECRET",
            "http://data.example.invalid/a",
            "/bad location",
            SOURCE,
        ):
            self.replies = [response(307, ("Location", destination))]
            self.dns.reset_mock()
            result = self.call("plan", SOURCE, "--probe", code=1)
            self.dns.assert_called_once()
            self.assertNotIn("SECRET", json.dumps(result))
            self.assertNotIn("://", json.dumps(result))
            self.prod[-1].close.assert_called_once()

    def test_denial_timeout_or_unsupported_does_not_fall_back_to_get(self):
        for status, reason in [
            (405, "head_not_supported"),
            (501, "head_not_supported"),
            (403, "source_access_denied"),
            (502, "source_http_status"),
        ]:
            self.replies = [response(status)]
            self.assertEqual(self.call("plan", SOURCE, "--probe", code=2)["reason"], reason)
            self.assertEqual(self.prod[-1].request.call_args.args[0], "HEAD")
            self.prod[-1].close.assert_called_once()
        with self.assertRaisesRegex(InputProblem, "download_deadline"):
            source_probe.probe(SOURCE, timeout=0)

    def test_full_s3_object_only(self):
        for kind in ("FULL_OBJECT", "COMPOSITE", None):
            reply = fields(("x-amz-checksum-sha256", ENC))
            if kind:
                reply["x-amz-checksum-type"] = kind
            expected = {"sha256": SHA} if kind == "FULL_OBJECT" else {}
            self.assertEqual(source_probe.evidence(reply), expected)

    def test_ambiguous_length_content_encoding_and_checksum_fail_closed(self):
        length = ("Content-Length", "21")
        sha = ("Repr-Digest", HEADER)
        for headers in [
            (length, length),
            (("Content-Length", "-1"),),
            (("Content-Length", "0"),),
            (("Transfer-Encoding", "chunked"),),
            (("Content-Encoding", "gzip"),),
            (("Content-Range", "bytes 0-10/21"),),
            (sha, sha),
            (("Repr-Digest", "sha-256=:YQ==:"),),
            (("Repr-Digest", HEADER + ", " + HEADER),),
            (("Repr-Digest", "sha-256=:?!#:"),),
            (
                sha,
                ("x-amz-checksum-type", "FULL_OBJECT"),
                ("x-amz-checksum-sha256", "A" * 43 + "="),
            ),
        ]:
            with self.subTest(headers=headers), self.assertRaises(InputProblem):
                source_probe.evidence(fields(*headers))
