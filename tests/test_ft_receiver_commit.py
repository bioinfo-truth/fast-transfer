"""Capacity faults and interrupted writes across receiver, queue and cleanup."""

import errno
import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_ft_expiry as expiry
from test_ft_relay_delivery import (
    InputProblem,
    RelayFixture,
    cli,
    dyn,
    identity,
    worker,
)


class Commit(RelayFixture):
    @property
    def part(self):
        return self.root / "incoming" / ("r2-" + identity(self.first)) / "data.part"

    def ledger(self):
        return json.loads((self.root / "allowance.json").read_bytes())

    def test_kernel_full_on_checkpoint_yields_slot_and_reuses_object(self):
        create = tempfile.mkstemp
        part = self.part

        def out_of_space(*args, **kwargs):
            fd, name = create(*args, **kwargs)
            if Path(name).parent == part.parent and part.exists() and part.stat().st_size:
                # Keep the real temporary pathname. Only the checkpoint fd
                # points at the kernel's full device, never the host disk.
                os.close(fd)
                fd = os.open("/dev/full", os.O_WRONLY)
            return fd, name

        with (
            patch.object(tempfile, "mkstemp", side_effect=out_of_space),
            self.assertRaisesRegex(InputProblem, "receiver-space") as failure,
        ):
            self.submit(self.first)
        self.assertEqual(failure.exception.__cause__.errno, errno.ENOSPC)
        self.assertEqual(part.stat().st_size, 0)
        self.assertEqual(json.loads((part.parent / "windows.json").read_bytes())["offset"], 0)
        row = self.ledger()
        self.assertIsNone(row["active"])
        self.assertEqual(
            row["retained"][identity(self.first)]["bytes"], len(self.files[self.first])
        )
        self.assertEqual(cli.transfer(self.first, None, "status")["failure"], "capacity")
        self.assertEqual(self.submit(self.second)["state"], "complete")
        writes = list(self.cloud.puts)
        self.now += 301
        self.assertEqual(self.submit(self.first)["state"], "complete")
        self.assertEqual(writes, self.cloud.puts)
        self.assertFalse(self.cloud.objects or self.ledger()["retained"])

    def test_quota_before_rename_preserves_prior_checkpoint(self):
        self.files[self.first] = gzip.compress(b"x" * (27 * dyn.Mi), compresslevel=0, mtime=0)
        (self.root / "allowance.json").unlink()
        self.configure()
        replace = os.replace

        def quota(src, dst):
            if (
                Path(dst).name == "windows.json"
                and len(json.loads(Path(src).read_bytes()).get("chunks", [])) == 2
            ):
                raise OSError(errno.EDQUOT, "quota")
            replace(src, dst)

        with (
            patch.object(os, "replace", side_effect=quota),
            self.assertRaisesRegex(InputProblem, "receiver-space"),
        ):
            self.submit(self.first)
        pos = cli.transfer(self.first, None, "status")["verified_bytes"]
        self.assertGreater(pos, 0)
        self.assertEqual(self.part.read_bytes(), self.files[self.first][:pos])
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 301
        self.assertEqual(self.submit(self.first)["state"], "complete")

    def test_directory_sync_after_rename_must_succeed_before_remote_delete(self):
        sync = os.fsync
        part = self.part

        def no_directory_sync(fd):
            if (
                part.exists()
                and part.stat().st_size
                and os.fstat(fd).st_ino == part.parent.stat().st_ino
            ):
                raise OSError(errno.ENOSPC, "directory not durable")
            sync(fd)

        with patch.object(os, "fsync", side_effect=no_directory_sync):
            for _ in range(2):
                with self.assertRaises(OSError):
                    self.submit(self.first)
                self.assertEqual(part.read_bytes(), self.files[self.first])
                self.assertEqual(self.ledger()["active"], identity(self.first))
                self.assertEqual(len(self.cloud.objects), 1)
        with patch.object(worker, "endpoint") as network:
            self.assertEqual(self.submit(self.first)["state"], "complete")
            network.assert_not_called()
        self.assertFalse(self.cloud.objects)

    def test_publish_sync_failure_keeps_staging_link_and_retries_without_network(self):
        folder = self.root / "deliveries" / ("r2-" + identity(self.first))
        dst = folder / "a.gz"
        sync = os.fsync

        def fail(fd):
            if dst.exists() and os.fstat(fd).st_ino == folder.stat().st_ino:
                raise OSError(errno.EIO, "publication not durable")
            sync(fd)

        with patch.object(os, "fsync", side_effect=fail), self.assertRaises(OSError):
            self.submit(self.first)
        self.assertTrue(self.part.samefile(dst))
        self.assertEqual(cli.transfer(self.first, None, "status")["state"], "window-closed")
        self.assertIsNone(self.ledger()["active"])
        self.assertFalse(self.cloud.objects)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        with patch.object(worker, "endpoint") as network, patch.object(os, "link") as link:
            self.assertEqual(self.submit(self.first)["state"], "complete")
            network.assert_not_called()
            link.assert_not_called()
        self.assertFalse(self.part.exists())
        self.assertEqual(dst.read_bytes(), self.files[self.first])


class Orphan(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = expiry.Expiry()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.env = fixture.env
        self.part = fixture.data

    def interrupt(self, second=False, expire=True):
        env = self.env
        if second:
            env.files[env.first] = gzip.compress(b"x" * (27 * dyn.Mi), compresslevel=0, mtime=0)
            env.configure()
        env.register()
        write = worker.write_chunk

        def die(stream, data, directory, reason):
            write(stream, data, directory, reason)
            if reason == "receiver-space" and (not second or self.fixture.state()["pos"]):
                raise SystemExit(72)

        with (
            patch.object(worker, "write_chunk", side_effect=die),
            self.assertRaises(SystemExit),
        ):
            env.submit(env.first)
        self.pos = self.fixture.state()["pos"]
        self.assertEqual(self.part.stat().st_size, self.pos + dyn.Mi)
        if not expire:
            return
        self.fixture.age()
        self.fixture.sweep()
        self.assertFalse(env.cloud.objects)
        self.assertEqual(self.fixture.state()["event"], "relay-expired")

    def test_reclaim_first_suffix_when_only_exact_capacity_remains(self):
        self.interrupt()

        def exact(directory):
            if directory == self.part.parent:
                return len(self.env.files[self.env.first]) - self.part.stat().st_size
            return 10**9

        with patch.object(worker, "room", side_effect=exact):
            self.assertEqual(self.env.submit(self.env.first)["state"], "complete")

    def test_reclaim_second_suffix_only_after_rechecking_prefix(self):
        self.interrupt(second=True)
        self.assertGreater(self.pos, 0)
        writes = list(self.env.cloud.puts)
        self.assertEqual(self.env.submit(self.env.first)["state"], "complete")
        self.assertEqual(self.env.cloud.puts.count(writes[0]), 1)

    def test_changed_verified_bytes_preserve_entire_file(self):
        self.interrupt(second=True)
        with self.part.open("r+b") as stream:
            stream.write(b"bad")
        before = self.part.read_bytes()
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.assertEqual(self.part.read_bytes(), before)
        self.assertFalse(self.env.cloud.objects or self.env.cloud.uploads)
        self.assertEqual(self.env.submit(self.env.second)["state"], "complete")

    def test_changed_file_or_hardlink_prevents_reclamation(self):
        self.interrupt()
        original = self.part.with_suffix(".saved")
        os.link(self.part, original)
        with self.assertRaisesRegex(InputProblem, "existing-part"):
            self.env.submit(self.env.first)
        self.part.unlink()
        self.part.write_bytes(original.read_bytes())
        with self.assertRaisesRegex(InputProblem, "existing-part"):
            self.env.submit(self.env.first)
        self.assertEqual(self.part.read_bytes(), original.read_bytes())
        self.assertIn("expired_window", self.fixture.state())
        self.assertFalse(self.env.cloud.objects or self.env.cloud.uploads)

    def test_space_probe_is_read_only_and_lost_repair_reply_is_idempotent(self):
        self.interrupt()
        old = self.part.read_bytes()
        env = self.env
        requests = []

        def lose(role, q):
            reply = env.rpc(role, q)
            requests.append(q["op"])
            if q["op"] == "space":
                self.assertEqual(self.part.read_bytes(), old)
            if q["op"] == "recover-tail":
                raise TimeoutError()
            return reply

        with patch.object(cli, "rpc", side_effect=lose), self.assertRaises(TimeoutError):
            env.submit(env.first)
        self.assertEqual(requests, ["space", "recover-tail"])
        self.assertEqual(self.part.stat().st_size, 0)
        self.assertIn("expired_window", self.fixture.state())
        self.assertFalse(env.cloud.objects or env.cloud.uploads)
        self.assertEqual(env.submit(env.first)["state"], "complete")

    def test_legacy_or_changed_intent_never_authorizes_expiry_trim(self):
        self.interrupt()
        journal = self.part.parent / "windows.json"
        original = json.loads(journal.read_bytes())
        before = self.part.read_bytes()
        for change in (None, {"length": 1}, {"sha": "0" * 64}, {"pos": 1}):
            with self.subTest(change=change):
                data = original.copy()
                if change is None:
                    data.pop("pending")
                else:
                    data["pending"] = {**original["pending"], **change}
                journal.write_text(json.dumps(data))
                with self.assertRaisesRegex(InputProblem, "existing-part"):
                    self.env.submit(self.env.first)
                self.assertEqual(self.part.read_bytes(), before)
                self.assertIn("expired_window", self.fixture.state())
                self.assertFalse(self.env.cloud.objects or self.env.cloud.uploads)

    def test_corrupt_prefix_before_expiry_blocks_replay_and_remote_delete(self):
        self.interrupt(second=True, expire=False)
        with self.part.open("r+b") as stream:
            stream.write(b"bad")
        before = self.part.read_bytes()
        objects = list(self.env.cloud.objects)
        self.assertTrue(objects)
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.assertEqual(self.part.read_bytes(), before)
        self.assertEqual(list(self.env.cloud.objects), objects)

    def test_live_object_reuses_only_confirmed_prefix_after_interrupted_write(self):
        self.interrupt(second=True, expire=False)
        writes = list(self.env.cloud.puts)
        self.assertTrue(self.env.submit(self.env.first)["gzip_verified"])
        self.assertEqual(self.env.cloud.puts, writes)
        self.assertFalse(self.env.cloud.objects)

    def test_prefix_rechecked_when_interrupted_window_already_rolled_back(self):
        self.interrupt(second=True, expire=False)
        with self.part.open("r+b") as stream:
            stream.truncate(self.pos)
            stream.write(b"bad")
        before = self.part.read_bytes()
        objects = list(self.env.cloud.objects)
        with self.assertRaisesRegex(InputProblem, "transport-hash"):
            self.env.submit(self.env.first)
        self.assertEqual(self.part.read_bytes(), before)
        self.assertEqual(list(self.env.cloud.objects), objects)
