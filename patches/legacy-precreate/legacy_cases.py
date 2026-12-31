"""Offline precreate rejection, lost replies and restart tests."""

import unittest
from unittest.mock import Mock

from fast_transfer.intake import InputProblem
from fast_transfer.orders import OrderQueue
from fast_transfer.r2_live_backend import R2LiveBackend
from fast_transfer.r2_order_runner import R2OrderRunner
from fast_transfer.r2_orders import R2Orders
from fast_transfer.r2_service import recover, status
from test_r2_order_runner import Backend
import test_r2_orders as state_tests


class RejectedBackend(Backend):
    def precreate_baidu(self, c, data):
        self.mark("precreate", c)
        raise InputProblem("r2_baidu_precreate_rejected")

    def confirm_stopped(self, c):
        self.mark("fence", c)
        return True

    def existing_r2_object(self, c, data):
        self.mark("head", c)
        if data["key"] in self.objects:
            return {"key": data["key"], "etag": "completed-etag", "bytes": 4}

    def delete_rejected_r2(self, c, data):
        self.delete_r2(c, data)


class CleanupTests(unittest.TestCase):
    add = state_tests.R2OrderTests.add

    def setUp(self):
        state_tests.R2OrderTests.setUp(self)
        self.add("A")
        self.backend = RejectedBackend()
        self.runner = R2OrderRunner(self.store, self.backend)

    def reopen(self):
        self.store = R2Orders(OrderQueue(self.root), self.tasks, self.policy, self.limits)
        return recover(self.store, self.backend)

    def check_held(self, reserved):
        self.assertIsNone(self.store.usage()["active"])
        self.assertEqual(self.store.usage()["r2_bytes"], reserved)
        (order,) = status(self.store)["orders"]
        self.assertEqual(order["state"], "held")
        self.assertEqual(order["files"][0]["phase"], "held")
        self.assertFalse(order["delivered"])
        if not reserved:
            self.assertEqual(order["files"][0]["r2_cleanup"], "confirmed_missing")

    def test_rejection_cleans_only_own_object_and_holds_order(self):
        self.backend.objects.add("other-order")
        result = self.runner.run_file()
        self.assertEqual(result["r2_cleanup"], "confirmed_missing")
        self.assertFalse(result["delivered"])
        self.assertEqual(self.backend.objects, {"other-order"})
        self.assertEqual(
            [row[0] for row in self.backend.calls][-4:], ["fence", "head", "delete", "missing"]
        )
        self.check_held(0)
        self.assertIsNone(self.reopen())

    def test_no_fence_no_delete(self):
        self.backend.confirm_stopped = lambda c: False
        result = self.runner.cycle(limit=1)
        self.assertEqual(result["steps"][0]["r2_cleanup"], "pending")
        self.assertEqual(status(self.store)["orders"][0]["files"][0]["r2_cleanup"], "pending")
        self.assertTrue(self.backend.objects)
        self.assertEqual(self.store.usage()["r2_bytes"], 4)
        self.backend.confirm_stopped = lambda c: True
        self.reopen()
        self.check_held(0)

    def test_replacement_is_protected(self):
        self.backend.existing_r2_object = lambda c, d: {"key": d["key"], "etag": "new", "bytes": 4}
        with self.assertRaisesRegex(InputProblem, "object_changed"):
            self.runner.run_file()
        self.assertTrue(self.backend.objects)
        self.assertEqual(self.store.usage()["r2_bytes"], 4)
        with self.assertRaisesRegex(InputProblem, "object_changed"):
            self.reopen()

    def test_lost_delete_response_reopens_without_repeating_writes(self):
        def lost(c, data):
            self.backend.delete_r2(c, data)
            raise TimeoutError()

        self.backend.delete_rejected_r2 = lost
        self.assertEqual(self.runner.cycle(limit=1)["steps"][0]["status"], "global_hold")
        self.assertEqual(self.store.usage()["r2_bytes"], 4)
        self.reopen()
        self.check_held(0)
        for kind in ("delete", "source", "precreate"):
            self.assertEqual(sum(row[0] == kind for row in self.backend.calls), 1)

    def test_missing_receipt_must_be_scoped_and_404(self):
        self.backend.confirm_r2_missing = lambda c, d: {"key": "other", "http_status": 404}
        with self.assertRaisesRegex(InputProblem, "cleanup_unconfirmed"):
            self.runner.run_file()
        self.backend.confirm_r2_missing = lambda c, d: {"key": d["key"], "http_status": 403}
        with self.assertRaisesRegex(InputProblem, "cleanup_unconfirmed"):
            self.reopen()
        self.assertEqual(self.store.usage()["r2_bytes"], 4)

    def test_unknown_precreate_with_object_keeps_reservation(self):
        self.backend.precreate_baidu = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.runner.run_file()
        self.reopen()
        self.assertTrue(self.backend.objects)
        self.check_held(4)

    def test_legacy_unknown_precreate_already_missing_reconciles_read_only(self):
        self.backend.precreate_baidu = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.runner.run_file()
        self.backend.objects.clear()
        result = self.reopen()
        self.assertEqual(result["reason"], "r2_precreate_unknown_source_missing")
        self.assertNotIn("delete", [row[0] for row in self.backend.calls])
        self.backend.precreate_baidu.assert_called_once()
        self.check_held(0)

    def test_live_adapter_conditional_delete_and_error_classification(self):
        b = R2LiveBackend.__new__(R2LiveBackend)
        b.service = "s"
        b.bucket = "fixture"
        b.expected_account_sha256 = "a" * 64
        b.observer = None
        b.metrics = []
        b.resident_rpc = Mock()
        b._s3 = Mock()
        b.delete_rejected_r2({}, {"key": "object", "r2_etag": '"old"'})
        b._s3.assert_called_once_with(
            "delete_object", Bucket="fixture", Key="object", IfMatch='"old"'
        )
        claim = dict(token="token", index=0, entry={}, job_id="job", data={}, request_id="A")
        legacy = {"kind": "error", "reason": "api_errno_20016"}
        error = {**legacy, "failed_method": "precreate"}
        for records, code, expected in [
            ([error], 1, "r2_baidu_precreate_rejected"),
            ([legacy], 1, "r2_rpc_precreate_failed"),
            ([{**error, "failed_method": "list"}], 1, "r2_rpc_precreate_failed"),
            ([{**error, "reason": "api_errno_1"}], 1, "r2_rpc_precreate_failed"),
            ([error], True, "r2_rpc_precreate_failed"),
            ([error], 255, "r2_rpc_precreate_failed"),
            ([{"kind": "result"}, error], 1, "r2_rpc_precreate_failed"),
            (
                [{"kind": "error", "reason": "control_network_or_json_failure"}],
                1,
                "r2_rpc_precreate_failed",
            ),
        ]:
            b.resident_rpc.execute.return_value = {"code": code, "records": records}
            with self.assertRaisesRegex(InputProblem, expected):
                b.precreate_baidu(claim, {})

    def test_old_pending_cleanup_does_not_authorize_delete(self):
        from fast_transfer.task import encoded, read_json

        self.backend.confirm_stopped = lambda c: False
        self.runner.cycle(limit=1)
        with self.store.queue._locked() as db, db:
            kind = "r2_precreate_cleanup"
            (raw,) = db.execute("SELECT intent FROM r2_operations WHERE kind=?", (kind,)).fetchone()
            legacy = {k: read_json(raw)[k] for k in ("key", "bytes", "etag")}
            db.execute("UPDATE r2_operations SET intent=? WHERE kind=?", (encoded(legacy), kind))
        self.backend.confirm_stopped = lambda c: True
        self.reopen()
        self.assertTrue(self.backend.objects)
        self.assertNotIn("delete", [row[0] for row in self.backend.calls])
        self.check_held(4)

    def test_only_precreate_method_can_prove_rejection(self):
        import io
        import json
        from experiments.baidu_oauth_resume import API, Client, Failure, PrecreateRejected

        client = Client.__new__(Client)
        client.opener = Mock()
        client.token = "fixture"
        for method, body, expected in (
            ("uinfo", {"errno": 20016}, False),
            ("create", {"errno": 20016}, False),
            ("precreate", {"errno": 20016}, True),
            ("list", {"errno": 20016}, False),
            ("precreate", {"errno": 20016, "return_type": 2}, False),
            ("precreate", {"errno": 20016, "uploadid": "x"}, False),
            ("precreate", {"errno": "20016"}, False),
            ("precreate", {"error_code": 20016}, False),
            ("precreate", {"errno": 1}, False),
        ):
            with self.subTest(method=method, body=body):
                client.opener.open.return_value = io.BytesIO(json.dumps(body).encode())
                client.opener.open.return_value.status = 200
                with self.assertRaises(Failure) as error:
                    client.json(
                        API, {"method": method}, {} if method in ("precreate", "create") else None
                    )
                self.assertEqual(isinstance(error.exception, PrecreateRejected), expected)

    def test_ambiguous_replies_have_no_cleanup_authority(self):
        import io
        from experiments.baidu_oauth_resume import API, Client, Failure, PrecreateRejected

        client = Client.__new__(Client)
        client.opener = Mock()
        client.token = "fixture"
        rejection = b'{"errno":20016}'
        for raw, http_status, remaining in (
            (b'{"errno":0,"errno":20016}', 200, 0),
            (b'{"errno":20016,"value":NaN}', 200, 0),
            (rejection.ljust(2 * 1024**2) + b"!", 200, 0),
            (rejection, 206, 0),
            (rejection, 200, 5),
            (b"[]", 200, 0),
        ):
            with self.subTest(size=len(raw), status=http_status, remaining=remaining):
                response = io.BytesIO(raw)
                response.status, response.length = http_status, remaining
                client.opener.open.return_value = response
                with self.assertRaises(Failure) as error:
                    client.json(API, {"method": "precreate"}, {})
                self.assertNotIsInstance(error.exception, PrecreateRejected)

    def test_pause_during_head_blocks_delete_until_resumed(self):
        head = self.backend.existing_r2_object

        def pause(claim, data):
            self.store.control("A", paused=True)
            return head(claim, data)

        self.backend.existing_r2_object = pause
        self.assertEqual(self.runner.cycle(limit=1)["steps"][0]["r2_cleanup"], "pending")
        self.assertNotIn("delete", [row[0] for row in self.backend.calls])
        self.assertEqual(self.store.usage()["r2_bytes"], 4)
        self.store.control("A", paused=False)
        self.backend.existing_r2_object = head
        self.reopen()
        self.check_held(0)
