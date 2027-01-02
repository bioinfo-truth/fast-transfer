"""Restart a real queue against local receiver files with a simulated storage service."""

import gzip
import json
import os
import sys
import unittest
from unittest.mock import patch

import test_ft_account as shared
from ft_public_worker import InputProblem, identity, save


class Finalization(unittest.TestCase):
    def setUp(self):
        env = self.env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        self.job = identity(env.first)
        self.path = env.root / (self.job + ".json")
        self.part = env.root / "incoming" / ("r2-" + self.job) / "data.part"
        self.dst = env.root / "deliveries" / ("r2-" + self.job) / "a.gz"
        self.client = sys.modules["ft206_relay"].client

    def state(self):
        return json.loads(self.path.read_bytes())

    def stop_at_finish(self, *, published=True):
        env = self.env
        env.register()

        def interrupt(role, q):
            if q["op"] == "finish":
                if published:
                    env.rpc(role, q)
                raise TimeoutError()
            return env.rpc(role, q)

        with (
            patch.object(shared.cli, "rpc", side_effect=interrupt),
            self.assertRaises(TimeoutError),
        ):
            env.submit(env.first)
        self.assertEqual(self.state()["event"], "window-closed")
        self.assertEqual(self.dst.exists(), published)
        self.assertFalse(env.cloud.objects or env.cloud.uploads)
        self.client.reset_mock()

    def zero_grant(self):
        env = self.env
        env.now += 1
        snapshot = dict(
            env.snapshot,
            observed_at=env.now,
            valid_until=env.now + 300,
            limit=shared.limits(0, 0, 0),
        )
        shared.account.install(env.root, snapshot)
        info = env.budget(env.first)
        self.assertEqual((info["a"], info["b"], info["available_peak"]), (0, 0, 0))
        self.assertTrue(info["allowed"])
        return env.ledger.read_bytes()

    def test_lost_publish_reply_with_no_new_storage_credit(self):
        self.stop_at_finish()
        env = self.env
        inode = self.dst.stat().st_ino
        before = self.zero_grant()
        with (
            patch.object(os, "link") as publish,
            patch.object(shared.cli, "rpc", side_effect=env.rpc) as rpc,
        ):
            receipt = env.submit(env.first)
            self.assertEqual(receipt, env.submit(env.first))
            publish.assert_not_called()
            self.assertEqual(
                [(c.args[0], c.args[1]["op"]) for c in rpc.call_args_list], [("sink", "finish")]
            )
        self.client.assert_not_called()
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(receipt["sha256"], shared.digest(env.files[env.first]))
        self.assertEqual(receipt["md5"], self.state()["publisher_md5"])
        self.assertEqual(self.dst.stat().st_ino, inode)
        self.assertEqual(env.budget(env.first)["recovery"], "verify-delivery")
        self.assertFalse(env.budget(env.second)["allowed"])
        self.assertEqual(before, env.ledger.read_bytes())

    def test_fully_staged_bytes_still_require_verification(self):
        self.stop_at_finish(published=False)
        before = self.zero_grant()
        with self.part.open("r+b") as stream:
            stream.write(b"damaged")
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.client.assert_not_called()
        self.assertFalse(self.dst.exists())
        self.assertNotIn("record", self.state())
        self.assertEqual(before, self.env.ledger.read_bytes())

    def test_expiry_and_wrong_project_deny_finish_until_valid_refresh(self):
        self.stop_at_finish()
        env = self.env
        env.now = env.snapshot["valid_until"]
        with patch.object(shared.cli, "rpc") as rpc:
            with self.assertRaisesRegex(PermissionError, "budget-expired"):
                env.submit(env.first)
            with self.assertRaisesRegex(PermissionError, "not-reserved"):
                shared.queue.transfer(shared.cli, env.first, claim=env.claim[env.second])
            rpc.assert_not_called()
        self.zero_grant()
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.client.assert_not_called()

    def test_missing_or_discontinuous_local_windows_cannot_publish(self):
        self.stop_at_finish(published=False)
        before = self.state()
        original = before["windows"][0]
        for rows in ([], [[1, *original[1:]]], [original, original], [[0, True, "a" * 64, 1]]):
            with self.subTest(rows=rows), patch.object(shared.cli, "rpc") as rpc:
                save(self.path, dict(before, windows=rows))
                self.assertEqual(self.env.budget(self.env.first)["reason"], "lost-checkpoint")
                with self.assertRaisesRegex(PermissionError, "lost-checkpoint"):
                    self.env.submit(self.env.first)
                rpc.assert_not_called()
        self.client.assert_not_called()
        self.assertFalse(self.dst.exists())

    def test_receiver_and_controller_must_agree_on_window_digests_before_publish(self):
        self.stop_at_finish(published=False)
        row = self.state()
        row["windows"][0][2] = "b" * 64
        save(self.path, row)
        with self.assertRaisesRegex(InputProblem, "lost-checkpoint"):
            self.env.submit(self.env.first)
        self.assertFalse(self.dst.exists())
        self.assertNotIn("record", self.state())
        self.assertEqual(self.state()["failure"]["category"], "integrity")

    def test_old_receiver_reply_without_window_proof_is_not_a_receipt(self):
        self.stop_at_finish()
        env = self.env

        def legacy(role, q):
            result = env.rpc(role, q)
            result.pop("windows_sha256", None)
            return result

        with (
            patch.object(shared.cli, "rpc", side_effect=legacy),
            self.assertRaisesRegex(InputProblem, "window-proof-required"),
        ):
            env.submit(env.first)
        self.assertNotIn("record", self.state())
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.client.assert_not_called()

    def test_restart_checks_previous_window_before_any_new_storage_operation(self):
        env = self.env
        env.files[env.first] = gzip.compress(b"a" * (27 * shared.dyn.Mi), compresslevel=0, mtime=0)
        env.configure()
        env.register()
        with self.assertRaises(SystemExit):
            shared.cli.transfer(env.first, None, "relay", cut=True, claim=env.claim[env.first])
        self.assertEqual(self.state()["event"], "window-closed")
        before = env.ledger.read_bytes()
        self.client.reset_mock()
        writes = list(env.cloud.puts)
        with self.part.open("r+b") as stream:
            stream.write(b"damaged")
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            env.submit(env.first)
        self.client.assert_not_called()
        self.assertEqual(writes, env.cloud.puts)
        self.assertEqual(before, env.ledger.read_bytes())
        self.assertEqual(env.submit(env.second)["state"], "complete")

    def second_window_drop(self, *, corrupt):
        env = self.env
        mi = shared.dyn.Mi
        env.files[env.first] = gzip.compress(b"x" * (27 * mi), compresslevel=0, mtime=0)
        env.configure()
        env.register()
        cutoff = 26 * mi + mi // 2

        def drop(url, *args, **kwargs):
            response, conn, redirects = env.read(url, *args, **kwargs)
            span = kwargs.get("byte_range")
            if span and span[1] >= cutoff:
                response.truncate(max(0, cutoff - span[0]))
                if corrupt and span[0] == cutoff:
                    with self.part.open("r+b") as f:
                        f.write(b"changed")
            return response, conn, redirects

        with (
            patch.object(shared.worker, "open_public", side_effect=drop),
            self.assertRaisesRegex(InputProblem, "transport-hash" if corrupt else "short-source"),
        ):
            env.submit(env.first)
        state = self.state()
        self.assertEqual(state["pos"], 21 * mi)
        key = env.cloud.created[1]
        self.assertEqual(state["window"]["upload"], key)
        self.assertEqual([p for k, p in env.cloud.puts if k == key], [1])
        before = json.loads(env.ledger.read_bytes())
        self.assertIsNone(before["active"])
        self.assertEqual(
            before["retained"][self.job]["bytes"], len(env.files[env.first]) - state["pos"]
        )
        self.assertEqual(env.submit(env.second)["state"], "complete")
        self.assertIn(key, env.cloud.uploads)
        return key

    def test_second_window_partial_upload_reuses_first_part_after_other_project(self):
        key = self.second_window_drop(corrupt=False)
        env = self.env
        env.now += 301
        receipt = env.submit(env.first)
        self.assertEqual(receipt["state"], "complete")
        self.assertEqual(self.dst.read_bytes(), env.files[env.first])
        self.assertEqual([p for k, p in env.cloud.puts if k == key], [1, 2])
        self.assertEqual(env.cloud.created.count(key), 1)
        self.assertFalse(env.cloud.uploads or env.cloud.objects)
        self.assertEqual(len(self.state()["windows"]), 2)

    def test_second_window_detects_changed_prefix_and_yields_without_remote_delete(self):
        key = self.second_window_drop(corrupt=True)
        env = self.env
        env.now += 301
        self.assertEqual(env.budget(env.first)["reason"], "transport-hash")
        with self.assertRaisesRegex(PermissionError, "transport-hash"):
            env.submit(env.first)
        self.assertEqual([p for k, p in env.cloud.puts if k == key], [1])
        self.assertFalse(self.dst.exists() or env.cloud.aborts)

    def test_final_close_before_slot_release_needs_no_extra_operations(self):
        env = self.env
        env.register()
        persist = shared.dyn.save

        def crash(path, row):
            if (
                path == env.ledger
                and not row["active"]
                and self.path.exists()
                and self.state()["event"] == "window-closed"
            ):
                raise SystemExit(72)
            persist(path, row)

        with patch.object(shared.dyn, "save", side_effect=crash), self.assertRaises(SystemExit):
            env.submit(env.first)
        self.assertEqual(json.loads(env.ledger.read_bytes())["active"], self.job)
        env.now += 1
        newer = dict(
            env.snapshot,
            observed_at=env.now,
            valid_until=env.now + 300,
            limit=shared.limits(60, 0, 0),
        )
        shared.account.install(env.root, newer)
        held = json.loads(env.ledger.read_bytes())
        self.assertEqual((held["a"], held["b"]), (0, 0))
        self.client.reset_mock()
        self.assertEqual(env.budget(env.first)["recovery"], "verify-delivery")
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.client.assert_not_called()
        self.assertEqual(json.loads(env.ledger.read_bytes()), dict(held, active=None))

    def test_malformed_finish_replies_cannot_advance_to_received(self):
        self.stop_at_finish()
        env = self.env
        for changed in (dict(verification="wrong"), dict(sha256=None), dict(size=True)):

            def bad_receipt(role, q):
                return dict(env.rpc(role, q), **changed)

            with (
                self.subTest(changed=changed),
                patch.object(shared.cli, "rpc", side_effect=bad_receipt),
                self.assertRaisesRegex(InputProblem, "receipt"),
            ):
                env.submit(env.first)
            self.assertNotIn("record", self.state())
        self.assertEqual(env.submit(env.first)["state"], "complete")
        self.client.assert_not_called()
