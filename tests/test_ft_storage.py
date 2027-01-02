"""Run both workers in private directories with in-memory network peers."""

from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from test_ft_relay_delivery import RelayFixture, cli, dyn, identity, InputProblem, response, worker
import ft_cleanup as gc


class StorageTests(RelayFixture):
    @property
    def base(self):
        return self.root / "incoming" / ("r2-" + identity(self.first))

    def test_missing_or_redirected_delivery_directory_blocks_storage(self):
        folder = self.root / "deliveries"
        folder.rmdir()
        with self.assertRaisesRegex(InputProblem, "receiver-layout"):
            self.submit(self.first)
        folder.symlink_to(self.root / "incoming")
        with self.assertRaisesRegex(InputProblem, "receiver-layout"):
            self.submit(self.first)
        self.assertFalse(self.cloud.created or self.base.exists())

    def test_different_delivery_device_blocks_storage(self):
        folder = self.root / "deliveries"
        original = Path.stat

        def stat(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == folder:
                return Mock(st_dev=info.st_dev + 1, st_mode=info.st_mode)
            return info

        with (
            patch.object(Path, "stat", stat),
            self.assertRaisesRegex(InputProblem, "receiver-filesystem"),
        ):
            self.submit(self.first)
        self.assertFalse(self.cloud.created or self.base.exists())

    def test_source_space_loss_parks_only_confirmed_parts(self):
        def available(path):
            if not isinstance(path, Path) and self.cloud.puts:
                return 0
            return 10**9

        with (
            patch.object(worker, "room", side_effect=available),
            self.assertRaisesRegex(InputProblem, "source-space"),
        ):
            self.submit(self.first)
        key = self.cloud.created[0]
        self.assertEqual(self.cloud.puts, [(key, 1)])
        self.assertEqual(cli.transfer(self.first, None, "status")["failure"], "capacity")
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 301
        self.assertEqual(self.submit(self.first)["state"], "complete")
        self.assertEqual(self.cloud.created.count(key), 1)
        self.assertEqual([i for k, i in self.cloud.puts if k == key], [1, 2])

    def test_kernel_enospc_before_put_closes_empty_upload(self):
        # A small write to the kernel's full device never fills the host disk.
        with open("/dev/full", "wb", buffering=0) as full:
            with self.assertRaisesRegex(InputProblem, "source-space") as failure:
                worker.write_chunk(full, b"x", self.root, "source-space")
            self.assertEqual(failure.exception.__cause__.errno, errno.ENOSPC)
            with (
                patch.object(worker.tempfile, "TemporaryFile", return_value=full),
                self.assertRaisesRegex(InputProblem, "source-space"),
            ):
                self.submit(self.second)
        self.assertFalse(self.cloud.puts or self.cloud.uploads or self.cloud.objects)
        self.assertIsNone(json.loads((self.root / "allowance.json").read_bytes())["active"])

    def test_receiver_space_drop_rolls_back_and_reuses_bound_object(self):
        part = self.base / "data.part"

        def available(path):
            if path == self.base and part.exists() and part.stat().st_size:
                return dyn.Mi - 1
            return 10**9

        with (
            patch.object(worker, "room", side_effect=available),
            self.assertRaisesRegex(InputProblem, "receiver-space"),
        ):
            self.submit(self.first)
        self.assertEqual(part.stat().st_size, 0)
        self.assertEqual(json.loads((self.base / "windows.json").read_bytes())["offset"], 0)
        self.assertEqual(len(self.cloud.objects), 1)
        ledger = self.root / "allowance.json"
        row = json.loads(ledger.read_bytes())
        self.assertEqual(row["gross_peak"] - row["peak"], len(self.files[self.first]))
        with self.assertRaisesRegex(PermissionError, "retry-pending"):
            self.submit(self.first)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        puts = list(self.cloud.puts)
        self.now += 301
        before = ledger.read_bytes()
        with (
            patch.object(worker, "room", return_value=0),
            self.assertRaisesRegex(InputProblem, "receiver-space"),
        ):
            self.submit(self.first)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(self.submit(self.first)["state"], "complete")
        self.assertFalse(json.loads(ledger.read_bytes())["retained"])
        self.assertEqual(self.cloud.puts, puts)
        self.assertFalse(self.cloud.objects)

    def test_parked_receiver_version_and_cleanup_budget_are_bound(self):
        def fail_receiver(stream, data, directory, reason):
            if reason == "receiver-space":
                raise InputProblem(reason)
            write(stream, data, directory, reason)

        write = worker.write_chunk
        with (
            patch.object(worker, "write_chunk", side_effect=fail_receiver),
            self.assertRaisesRegex(InputProblem, "receiver-space"),
        ):
            self.submit(self.second)
        key, obj = next(iter(self.cloud.objects.items()))
        job = identity(self.second)
        path = self.root / (job + ".json")
        os.utime(path, (self.now, self.now))
        stamp = datetime.fromtimestamp(self.now, timezone.utc)
        self.now += 301
        obj["ETag"] = "new"
        with self.assertRaisesRegex(InputProblem, "binding"):
            self.submit(self.second)
        ledger = self.root / "allowance.json"

        def row():
            return json.loads(ledger.read_bytes())

        def inventory(**kwargs):
            items = (
                [dict(Key=key, ETag=obj["ETag"], Size=obj["ContentLength"], LastModified=stamp)]
                if self.cloud.objects
                else []
            )
            return dict(IsTruncated=False, Contents=items)

        def sweep():
            gc.sweep(self.root, lambda: (self.cloud, "test"), self.now, daily=True)

        with (
            patch.dict(os.environ, FT_PAUSE_RETENTION_HOURS="1"),
            patch.object(self.cloud, "list_objects_v2", inventory, create=True),
        ):
            sweep()
            self.assertIn(key, self.cloud.objects)
            self.now += 3600
            with self.assertRaisesRegex(InputProblem, "review-required"):
                sweep()
            self.assertIn(key, self.cloud.objects)
            self.assertEqual(row()["retained"][job]["etag"], "version")
            obj["ETag"] = "version"
            sweep()
        self.assertFalse(self.cloud.objects or row()["retained"])
        self.assertEqual(row()["peak"], row()["gross_peak"])
        self.assertEqual(self.submit(self.second)["state"], "complete")

    def sink(self, pos, data):
        q = dict(
            op="sink",
            pos=pos,
            url=self.first,
            cap="fake",
            etag='"stable"',
            meta=dict(size=12),
            length=len(data),
            sha=hashlib.sha256(data).hexdigest(),
        )
        conn = Mock()
        conn.getresponse.return_value = response(
            data, ETag=q["etag"], **{"Content-Length": str(len(data))}
        )
        with patch.object(worker, "endpoint", return_value=(conn, "/fake")):
            return worker.sink(q, "fake", identity(self.first))

    def test_quota_error_on_sync_preserves_verified_prefix(self):
        self.sink(0, b"abc")
        part = self.base / "data.part"
        real_sync = os.fsync
        failed = False

        def sync(fd):
            nonlocal failed
            if os.fstat(fd).st_ino == part.stat().st_ino and not failed:
                failed = True
                raise OSError(errno.EDQUOT, "quota")
            real_sync(fd)

        with (
            patch.object(os, "fsync", side_effect=sync),
            self.assertRaisesRegex(InputProblem, "receiver-space"),
        ):
            self.sink(3, b"def")
        self.assertEqual(part.read_bytes(), b"abc")
        self.assertEqual(self.sink(3, b"def"), dict(offset=6))
        self.assertEqual(part.read_bytes(), b"abcdef")

    def test_orphan_tail_trim_requires_private_file_and_matching_journal(self):
        self.sink(0, b"abc")
        part = self.base / "data.part"
        with part.open("ab") as f:
            f.write(b"unconfirmed")
        other = self.root / "other"
        os.link(part, other)
        with self.assertRaisesRegex(InputProblem, "existing-part"):
            self.sink(3, b"def")
        self.assertEqual(other.read_bytes(), b"abcunconfirmed")
        other.unlink()
        with patch.object(worker, "room", side_effect=lambda _: 6 - part.stat().st_size):
            self.assertEqual(self.sink(3, b"def"), dict(offset=6))
        self.assertEqual(part.read_bytes(), b"abcdef")

    def test_ambiguous_checkpoint_save_does_not_undo_committed_data(self):
        save = worker.save

        def lose_response(path, data):
            save(path, data)
            if data["offset"]:
                raise OSError(errno.ENOSPC, "after rename")

        with patch.object(worker, "save", side_effect=lose_response), self.assertRaises(OSError):
            self.sink(0, b"abc")
        self.assertEqual((self.base / "data.part").read_bytes(), b"abc")
        self.assertEqual(self.sink(0, b"abc"), dict(offset=3))

    def test_short_write_is_not_a_complete_chunk(self):
        stream = Mock()
        stream.write.return_value = 1
        with self.assertRaisesRegex(InputProblem, "receiver-space"):
            worker.write_chunk(stream, b"abc", self.root, "receiver-space")

    def test_local_payload_high_water(self):
        samples = {"source-space": [], "receiver-space": []}
        write = worker.write_chunk

        def sample(stream, data, directory, reason):
            write(stream, data, directory, reason)
            info = os.fstat(stream.fileno())
            samples[reason].append((info.st_size, info.st_blocks * 512))

        with patch.object(worker, "write_chunk", side_effect=sample):
            self.assertEqual(self.submit(self.first)["state"], "complete")
        peak = {k: [max(column) for column in zip(*rows)] for k, rows in samples.items()}
        self.assertLessEqual(peak["source-space"][0], 6 * dyn.Mi)
        self.assertEqual(peak["receiver-space"][0], len(self.files[self.first]))
        if os.environ.get("FT_REPORT_TEST_PEAK") == "1":
            print(json.dumps(peak, sort_keys=True))
