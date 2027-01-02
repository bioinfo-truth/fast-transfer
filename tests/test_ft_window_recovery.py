"""Synthetic reader and object endpoint. Never issues a network request."""

import hashlib
import io
import unittest
from unittest.mock import Mock, patch

from scripts import ft_window as window


class WindowRecovery(unittest.TestCase):
    def setUp(self):
        self.payload = b"abcdefgh"
        self.tag = lambda b: '"' + hashlib.md5(b).hexdigest() + '"'
        self.q = dict(
            url="https://example.org/fixture",
            length=8,
            pos=0,
            step=4,
            meta=dict(size=8, tag='"fixed"', expected=None),
            parts=[dict(done=self.tag(self.payload[:4])), dict(cap="missing")],
        )
        self.conn = Mock()
        self.conn.getresponse.return_value.status = 200
        self.conn.getresponse.return_value.getheader.return_value = self.tag(b"efgh")
        self.enterContext(patch.object(window, "room", return_value=10**9))
        self.endpoint = self.enterContext(
            patch.object(window, "endpoint", return_value=(self.conn, "/fixture"))
        )

    def send(self, payload):
        body = io.BytesIO(payload)
        body.getheader = lambda k, default=None: {"ETag": '"fixed"'}.get(k, default)
        with patch.object(window, "open_public", return_value=(body, Mock(), 0)):
            return window.send(self.q, "object")

    def test_only_missing_part_and_full_hash(self):
        result = self.send(self.payload)
        self.endpoint.assert_called_once_with("missing", "object")
        self.assertEqual(result["sha"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(len(result["parts"]), 2)

    def test_short_read_never_puts_truncated_part(self):
        self.q["meta"]["tag"] = None
        with self.assertRaisesRegex(ValueError, "short-source"):
            self.send(self.payload[:-1])
        self.endpoint.assert_not_called()

    def test_changed_confirmed_bytes_stop_before_write(self):
        with self.assertRaisesRegex(ValueError, "part-changed"):
            self.send(b"1234efgh")
        self.endpoint.assert_not_called()

    def test_storage_service_error_never_becomes_source_retry(self):
        for status in (429, 503):
            with self.subTest(status=status):
                self.conn.getresponse.return_value.status = status
                with self.assertRaisesRegex(ValueError, "part-unconfirmed"):
                    self.send(self.payload)
        self.assertEqual(self.conn.request.call_count, 2)

    def test_timeout_during_put_is_not_a_source_failure(self):
        self.conn.getresponse.side_effect = TimeoutError()
        with self.assertRaisesRegex(ValueError, "part-outcome-unknown"):
            self.send(self.payload)
        self.conn.request.assert_called_once()

    def test_short_middle_part_resumes_exact_byte_and_keeps_whole_hash(self):
        first, rest = io.BytesIO(b"abcdef"), io.BytesIO(b"gh")
        first.getheader = lambda k, default=None: {"ETag": '"fixed"'}.get(k, default)
        rest.getheader = lambda k, default=None: {
            "ETag": '"fixed"',
            "Content-Range": "bytes 6-7/8",
            "Content-Length": "2",
        }.get(k, default)
        with (
            patch.object(
                window, "open_public", side_effect=[(first, Mock(), 0), (rest, Mock(), 0)]
            ) as opened,
            patch.object(window.time, "sleep"),
        ):
            result = window.send(self.q, "object")
        self.assertEqual(opened.call_args.kwargs["byte_range"], (6, 7))
        self.assertEqual(opened.call_args.kwargs["if_match"], '"fixed"')
        self.assertEqual(result["sha"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(result["parts"][1]["ETag"], self.tag(b"efgh"))
        self.conn.request.assert_called_once()
        self.assertTrue(first.closed and rest.closed)

    def test_new_version_during_partial_read_is_not_spliced(self):
        first, rest = io.BytesIO(b"abcdef"), io.BytesIO(b"gh")
        first.getheader = lambda k, default=None: {"ETag": '"fixed"'}.get(k, default)
        rest.getheader = lambda k, default=None: {"ETag": '"changed"'}.get(k, default)
        with (
            patch.object(
                window, "open_public", side_effect=[(first, Mock(), 0), (rest, Mock(), 0)]
            ),
            patch.object(window.time, "sleep"),
            self.assertRaisesRegex(ValueError, "source-changed"),
        ):
            window.send(self.q, "object")
        self.endpoint.assert_not_called()
        self.assertTrue(first.closed and rest.closed)
