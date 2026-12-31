"""Recover through the scheduler, not by bypassing the queue with a direct run."""

import json
import os
from unittest.mock import patch

from test_ft_relay_delivery import RelayFixture, cli, dyn, identity, InputProblem, worker


class ReconcileQueue(RelayFixture):
    def state(self):
        return json.loads((self.root / (identity(self.first) + ".json")).read_bytes())

    def ledger(self):
        return json.loads((self.root / "allowance.json").read_bytes())

    def lose_sink_response(self):
        def lost(role, request):
            reply = self.rpc(role, request)
            if request["op"] == "sink":
                raise TimeoutError()
            return reply

        with patch.object(cli, "rpc", side_effect=lost), self.assertRaises(TimeoutError):
            self.submit(self.first)
        self.assertEqual(self.state()["event"], "object-bound")
        self.assertEqual(len(self.cloud.objects), 1)

    def test_missing_binding_does_not_restart_from_scratch(self):
        self.lose_sink_response()
        state = self.state()
        state.pop("meta")
        (self.root / (identity(self.first) + ".json")).write_text(json.dumps(state))
        before = self.ledger()
        with patch.object(cli, "rpc") as rpc:
            status = cli.transfer(self.first, None, "budget")
            self.assertFalse(status["allowed"])
            self.assertEqual(status["reason"], "lost-checkpoint")
            self.assertEqual(status["recovery"], "reconcile-object-and-upload")
            with self.assertRaisesRegex(PermissionError, "lost-checkpoint"):
                self.submit(self.first)
            with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
                cli.transfer(self.first, None, "relay")
            rpc.assert_not_called()
        self.assertEqual(self.ledger(), before)
        self.assertEqual(len(self.cloud.objects), 1)

    def test_unknown_write_is_reported_without_reissuing_the_request(self):
        with (
            patch.object(worker, "send", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            self.submit(self.first)
        before = self.ledger()
        result = cli.transfer(self.first, None, "budget")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "part-outcome-unknown")
        self.assertEqual(result["recovery"], "reconcile-object-and-upload")
        self.assertNotIn(self.cloud.created[0], str(result))
        with self.assertRaisesRegex(PermissionError, "part-outcome-unknown"):
            self.submit(self.first)
        self.assertEqual(self.ledger(), before)
        self.assertFalse(self.cloud.puts)

    def test_unconfirmed_storage_response_overrides_previous_source_backoff(self):
        self.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first)
        self.now += 301
        self.interrupt = False
        endpoint = self.endpoint

        def storage_503(cap, key):
            conn, path = endpoint(cap, key)
            if isinstance(cap, list):
                # Simulate the bytes arriving, followed by an ambiguous 503.
                send = conn.request.side_effect

                def unconfirmed(*args, **kwargs):
                    send(*args, **kwargs)
                    conn.getresponse.return_value.status = 503

                conn.request.side_effect = unconfirmed
            return conn, path

        with (
            patch.object(worker, "endpoint", side_effect=storage_503),
            self.assertRaisesRegex(InputProblem, "part-unconfirmed"),
        ):
            self.submit(self.first)
        before = self.ledger()
        self.assertEqual(before["active"], identity(self.first))
        for mode in ("status", "budget"):
            result = cli.transfer(self.first, None, mode)
            self.assertEqual(result["reason"], "part-outcome-unknown")
            self.assertEqual(result["recovery"], "reconcile-object-and-upload")
            self.assertNotIn("next_retry", result)
        with self.assertRaisesRegex(PermissionError, "part-outcome-unknown"):
            self.submit(self.first)
        self.assertEqual(self.ledger(), before)
        self.assertEqual([i for _, i in self.cloud.puts], [1, 2])
        self.assertFalse(self.cloud.aborts)

    def test_lost_abort_receipt_needs_explicit_reentry_and_confirmed_absence(self):
        abort = self.cloud.abort_multipart_upload

        def lost(**kw):
            abort(**kw)
            raise TimeoutError()

        with (
            patch.object(worker, "send", side_effect=InputProblem("source-connection")),
            patch.object(self.cloud, "abort_multipart_upload", side_effect=lost),
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            self.submit(self.first)
        self.assertTrue(self.state()["window"]["aborting"])
        self.now += 301
        with self.assertRaisesRegex(PermissionError, "cleanup-unknown"):
            self.submit(self.first)
        with (
            patch.object(self.cloud, "list_multipart_uploads", return_value={}),
            self.assertRaisesRegex(InputProblem, "cleanup-unknown"),
        ):
            cli.transfer(self.first, None, "relay")
        self.assertTrue(self.state()["window"]["aborting"])
        self.assertEqual(self.ledger()["active"], identity(self.first))
        self.assertFalse(self.cloud.puts)
        self.assertEqual(cli.transfer(self.first, None, "relay")["state"], "complete")
        self.assertEqual(len(self.cloud.aborts), 1)
        self.assertFalse(self.ledger()["active"])

    def test_lost_sink_response_does_not_repeat_get_or_republish(self):
        self.lose_sink_response()
        with (
            patch.object(worker, "endpoint") as network,
            patch.object(os, "link", wraps=os.link) as publish,
        ):
            receipt = self.submit(self.first)
            self.assertTrue(receipt["gzip_verified"])
            self.assertEqual(self.submit(self.first), receipt)
            publish.assert_called_once()
            network.assert_not_called()
        self.assertFalse(self.cloud.objects or self.ledger()["active"])
        self.assertEqual(self.submit(self.second)["state"], "complete")

    def test_stale_receiver_bytes_prevent_deletion(self):
        self.lose_sink_response()
        part = next((self.root / "incoming").glob("*/data.part"))
        with part.open("r+b") as stream:
            stream.write(b"X")
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.submit(self.first)
        self.assertEqual(len(self.cloud.objects), 1)
        self.assertFalse(list((self.root / "deliveries").iterdir()))
        with self.assertRaisesRegex(PermissionError, "transport-hash"):
            self.submit(self.first)

    def test_old_receiver_without_proof_cannot_authorize_deletion(self):
        self.lose_sink_response()

        def old(role, request):
            reply = self.rpc(role, request)
            reply.pop("verified_tail", None)
            return reply

        with (
            patch.object(cli, "rpc", side_effect=old),
            self.assertRaisesRegex(InputProblem, "lost-checkpoint"),
        ):
            self.submit(self.first)
        self.assertEqual(len(self.cloud.objects), 1)
        self.assertEqual(self.state()["pos"], 0)

    def test_lost_delete_response_resumes_via_queue(self):
        delete = self.cloud.delete_object

        def lost(**kw):
            delete(**kw)
            raise TimeoutError()

        with patch.object(self.cloud, "delete_object", side_effect=lost) as calls:
            with self.assertRaises(TimeoutError):
                self.submit(self.first)
            self.assertEqual(self.state()["event"], "window-verified")
            self.assertFalse(self.cloud.objects)
            with patch.object(worker, "endpoint") as network:
                self.assertEqual(self.submit(self.first)["state"], "complete")
                network.assert_not_called()
            calls.assert_called_once()
        self.assertEqual(self.submit(self.second)["state"], "complete")

    def test_replaced_object_never_replayed_or_deleted(self):
        with (
            patch.object(self.cloud, "delete_object", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            self.submit(self.first)
        key, obj = next(iter(self.cloud.objects.items()))
        obj["ETag"] = "replacement"
        with self.assertRaisesRegex(InputProblem, "binding"):
            self.submit(self.first)
        self.assertIn(key, self.cloud.objects)
        with self.assertRaisesRegex(PermissionError, "binding"):
            self.submit(self.first)
        self.assertFalse(list((self.root / "deliveries").iterdir()))

    def test_no_receiver_checkpoint_after_confirmed_sink(self):
        with (
            patch.object(self.cloud, "delete_object", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            self.submit(self.first)
        next((self.root / "incoming").glob("*/data.part")).unlink()
        with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
            self.submit(self.first)
        self.assertEqual(len(self.cloud.objects), 1)
        self.assertEqual(self.state()["pos"], 0)

    def test_exit_after_close_before_ledger_release_does_not_wedge_other_jobs(self):
        pid = os.fork()
        if not pid:
            save = dyn.save

            def crash(path, row):
                if (
                    path.name == "allowance.json"
                    and row.get("active") is None
                    and self.cloud.created
                ):
                    os._exit(75)
                save(path, row)

            try:
                with patch.object(dyn, "save", side_effect=crash):
                    self.submit(self.first)
            finally:
                os._exit(1)
        _, code = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(code), 75)
        self.assertEqual(self.state()["event"], "window-closed")
        before = self.ledger()
        self.assertEqual(before["active"], identity(self.first))
        with patch.object(worker, "endpoint") as network:
            self.assertEqual(self.submit(self.first)["state"], "complete")
            network.assert_not_called()
        self.assertEqual(self.ledger(), dict(before, active=None))
        self.assertEqual(self.submit(self.second)["state"], "complete")
