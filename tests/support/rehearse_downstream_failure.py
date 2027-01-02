"""Use the two extracted runtimes and synthetic peers to reproduce issue #10."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import test_ft_expiry as expiry
import test_task_upload as upload


class DownstreamFailure(unittest.TestCase):
    def setUp(self):
        self.relay = expiry.Expiry()
        self.addCleanup(self.relay.doCleanups)
        self.relay.setUp()
        self.env = self.relay.env
        self.enterContext(patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="24"))
        self.env.snapshot.update(
            valid_until=self.env.now + 3 * 86400, period_end=self.env.now + 5 * 86400
        )

    def test_precreate_rejected_after_local_publish(self):
        self.env.register()
        self.reject_after_publish()

    def test_lost_sink_ack_then_expiry_then_precreate_rejected(self):
        relay = self.relay
        relay.interrupt()  # includes one hour of simulated inactivity
        puts = list(relay.cloud.puts)
        self.assertTrue(puts)
        relay.sweep()
        self.assertTrue(relay.cloud.objects)
        self.env.now += 23 * 3600
        relay.sweep()
        self.assertFalse(relay.cloud.objects)
        self.assertEqual(relay.data.read_bytes(), self.env.files[self.env.first])
        with patch.object(expiry.shared.worker, "endpoint") as network:
            receipt = self.env.submit(self.env.first)
            network.assert_not_called()
        self.assertEqual(relay.cloud.puts, puts)
        self.reject_after_publish(receipt)

    def reject_after_publish(self, receipt=None):
        env = self.env
        if receipt is None:
            receipt = env.submit(env.first)
        self.assertEqual(receipt["state"], "complete")
        local = env.root / "deliveries" / ("r2-" + self.relay.job) / "a.gz"
        # The fixture bridges local bytes, not the private production scheduler.
        client = upload.TaskUploadTests()
        self.addCleanup(client.doCleanups)
        client.setUp()
        client.data = {local.name: local.read_bytes()}
        client.configure()
        entry = client.manifest["files"][0]
        self.assertEqual((entry["size"], entry["md5"]), (receipt["size"], receipt["md5"]))
        self.assertEqual(upload.sha(local), receipt["sha256"])
        client.prepare()
        source = client.task.source_path(0, entry)
        calls = []
        exchange = upload.MemoryAPI.exchange

        def reject(api, req):
            if req.params.get("method") != "precreate":
                return exchange(api, req)
            req.validate()
            form = parse_qs(req.body.decode("ascii"), strict_parsing=True)
            self.assertEqual(Path(form["path"][0]).name, local.name)
            self.assertEqual(form["size"], [str(receipt["size"])])
            self.assertTrue(json.loads(form["block_list"][0]))
            self.assertFalse(env.cloud.objects or env.cloud.uploads)
            self.assertFalse(self.relay.ledger()["active"])
            calls.append("precreate")
            return upload.reply({"errno": 20016})

        with patch.object(upload.MemoryAPI, "exchange", reject):
            with self.assertRaisesRegex(upload.StageFailure, "protocol_api_error"):
                client.run_upload()
        self.assertEqual(calls, ["precreate"])
        self.assertFalse(client.cloud.sessions)
        self.assertTrue(client.last.client.stopped)
        self.assertEqual(env.submit(env.second)["state"], "complete")
        env.now += 86401
        self.relay.sweep()
        self.relay.sweep()
        self.assertFalse(env.cloud.objects or env.cloud.uploads)
        self.assertEqual(upload.sha(source), receipt["sha256"])
        self.assertEqual(upload.sha(local), receipt["sha256"])
        reopened = upload.Task(client.root, client.task.job_id)
        view = reopened.view()
        self.assertFalse(view["delivered"])
        self.assertEqual(view["unknown_operations"], 1)
        with reopened.locked() as db:
            self.assertEqual(
                db.execute("SELECT operation FROM operations WHERE outcome='unknown'").fetchone()[
                    0
                ],
                "precreate",
            )
        factory = Mock()
        with self.assertRaisesRegex(
            upload.StageFailure, "task_unknown_operation_requires_inspection"
        ):
            upload.run_next(reopened, factory, upload.ACCOUNT)
        factory.assert_not_called()
