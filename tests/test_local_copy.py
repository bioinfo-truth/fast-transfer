"""Temporary private directories, plain text and simulated Linux mount identities."""

import errno
import hashlib
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import mock_open, patch

from fast_transfer import local_copy as copy
from fast_transfer.intake import InputProblem
from fast_transfer.local_jobs import acquire, directory
from fast_transfer.space import MARGIN, RESERVE


class Hook(io.BytesIO):
    def __init__(self, data, callback):
        super().__init__(data)
        self.callback = callback

    def read(self, n):
        self.callback(self.tell())
        return super().read(n)


class LocalCopy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mount = self.root / "point"
        self.dest = self.mount / "output"
        self.dest.mkdir(mode=0o700, parents=True)
        self.name = "notes.txt"
        self.final = self.dest / self.name
        self.data = b"Table 01\nTable 02\nTable 03\n"
        self.entry = dict(name=self.name, size=len(self.data), source={})
        self.hashes = dict(
            md5=hashlib.md5(self.data).hexdigest(), sha256=hashlib.sha256(self.data).hexdigest()
        )
        self.fs = SimpleNamespace(f_flag=0, f_frsize=4096, f_bavail=20 * 1024**3 // 4096)
        for guard in (
            patch.object(copy, "BLOCK", 8),
            patch.object(copy.os, "fstatvfs", return_value=self.fs),
            patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state")),
            patch("socket.getaddrinfo", side_effect=AssertionError("offline")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def send(self, stream=None, **options):
        options.setdefault("directory", self.dest)
        return copy.upload(
            stream if stream is not None else io.BytesIO(self.data),
            self.entry,
            self.hashes,
            **options,
        )

    def problem(self, reason, func, *args, **kwargs):
        with self.assertRaises(InputProblem) as caught:
            func(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), ("manual_review", reason))
        self.assertNotIn(str(self.root), str(caught.exception))
        self.assertNotIn("PRIVATE", str(caught.exception))

    def mount_ids(self):
        # These are ordinary directories. Treat their inodes as a mount in this test only.
        ids = {self.mount.stat().st_ino: 20, self.dest.stat().st_ino: 20}
        guard = patch.object(copy, "_mount_id", side_effect=lambda fd: ids.get(os.fstat(fd).st_ino, 10))
        guard.start()
        self.addCleanup(guard.stop)
        return ids

    def test_validate_requires_a_real_private_absolute_directory_without_symlinks(self):
        copy.validate(self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.problem("delivery_path_unavailable", copy.validate, self.root / "missing")
        for bad in (Path("relative"), self.dest / ".." / "output", Path("/"), self.root / ".ft"):
            self.problem("unsafe_delivery_directory", copy.validate, bad)
        for name, target, suffix in (("alias", self.dest, ""), ("alias-parent", self.mount, "output")):
            alias = self.root / name
            alias.symlink_to(target)
            self.problem("unsafe_delivery_directory", copy.validate, alias / suffix)
        self.dest.chmod(0o750)
        self.problem("unsafe_delivery_directory", copy.validate, self.dest)
        self.dest.chmod(0o700)
        with directory(self.dest) as fd:
            self.assertTrue(acquire(fd))
            self.problem("delivery_directory_busy", self.send)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_reopen_temporary_target_before_publication_and_skip_identical_content(self):
        identity = copy.validate(self.dest)
        read, write = os.read, os.write
        reads = []

        def inspect(fd, count):
            self.assertFalse(self.final.exists())
            chunk = read(fd, count)
            reads.append(chunk)
            return chunk

        with patch.object(os, "read", side_effect=inspect), patch.object(
            os, "write", side_effect=lambda fd, buf: write(fd, buf[:3])
        ):
            result = self.send(identity=identity)
        self.assertEqual(b"".join(reads), self.data)
        self.assertEqual(result, dict(status="verified", existing=False,
                                     sha256=self.hashes["sha256"], bytes=len(self.data)))
        self.assertEqual(self.final.read_bytes(), self.data)
        info = self.final.stat()
        self.assertEqual((info.st_mode & 0o777, info.st_nlink), (0o600, 1))
        self.assertEqual(list(self.dest.iterdir()), [self.final])
        self.fs.f_bavail = 0
        repeated = self.send(Hook(self.data, lambda n: self.fail("unnecessary source read")))
        self.assertEqual(repeated, dict(result, existing=True))
        self.assertEqual(self.final.stat().st_ino, info.st_ino)
        self.assertEqual(self.final.stat().st_mtime_ns, info.st_mtime_ns)

    def test_existing_conflicts_links_pipes_and_unrelated_files_are_untouched(self):
        other = self.dest / "unrelated"
        other.write_bytes(self.data)
        for body in (b"wrong", b"!" * len(self.data)):
            self.final.write_bytes(body)
            self.problem("delivery_file_conflict", self.send)
            self.assertEqual(self.final.read_bytes(), body)
        self.final.unlink()
        self.final.symlink_to(other)
        self.problem("delivery_file_conflict", self.send)
        self.assertTrue(self.final.is_symlink())
        self.final.unlink()
        os.link(other, self.final)
        self.problem("delivery_file_conflict", self.send)
        self.assertEqual(other.stat().st_nlink, 2)
        self.final.unlink()
        os.mkfifo(self.final)
        self.problem("delivery_file_conflict", self.send)
        self.assertTrue(self.final.is_fifo())
        self.final.unlink()
        self.final.mkdir()
        self.problem("delivery_file_conflict", self.send)
        self.assertTrue(self.final.is_dir())
        self.assertEqual(other.read_bytes(), self.data)

    def test_truncated_extended_and_changed_input_never_publish(self):
        for data, code in (
            (self.data[:-1], "source_size_mismatch"),
            (self.data + b"!", "source_size_mismatch"),
            (b"!" * len(self.data), "source_checksum_mismatch"),
        ):
            self.problem(code, self.send, io.BytesIO(data))
            self.assertEqual(list(self.dest.iterdir()), [])
        self.entry["name"] = "../escape"
        self.problem("invalid_filename", self.send)
        self.assertFalse((self.mount / "escape").exists())

    def test_space_floor_before_and_during_copy_and_read_only_volume(self):
        self.fs.f_flag = os.ST_RDONLY
        self.problem("delivery_read_only", copy.validate, self.dest)
        self.fs.f_flag = 0
        floor = (RESERVE + MARGIN) // self.fs.f_frsize
        self.fs.f_bavail = floor
        self.problem("disk_budget_exceeded", self.send, Hook(self.data, lambda n: self.fail("too late")))
        self.fs.f_bavail = floor + 1

        def fill(offset):
            if offset:
                self.fs.f_bavail = floor

        self.problem("disk_budget_exceeded", self.send, Hook(self.data, fill))
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_io_errors_remain_private_and_staged_files_are_removed(self):
        for operation, number, reason in (
            ("write", errno.ENOSPC, "disk_budget_exceeded"),
            ("fsync", errno.EIO, "delivery_io_failed"),
            ("read", errno.EIO, "delivery_io_failed"),
            ("link", errno.EOPNOTSUPP, "delivery_publish_unsupported"),
        ):
            with self.subTest(operation=operation), patch.object(
                os, operation, side_effect=OSError(number, "PRIVATE")
            ):
                self.problem(reason, self.send)
            self.assertEqual(list(self.dest.iterdir()), [])
        with patch.object(os, "read", side_effect=lambda fd, count: b"?" * count):
            self.problem("delivery_readback_mismatch", self.send)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_file_published_by_another_process_wins_the_name(self):
        link = os.link

        def publish(*args, **kwargs):
            self.final.write_bytes(b"preserve")
            return link(*args, **kwargs)

        with patch.object(os, "link", side_effect=publish):
            self.problem("delivery_file_conflict", self.send)
        self.assertEqual(self.final.read_bytes(), b"preserve")
        self.assertEqual(list(self.dest.iterdir()), [self.final])

    def test_never_remove_someone_elses_temporary_name(self):
        moved = self.root / "moved"

        def substitute(offset):
            if not offset:
                temp, = self.dest.iterdir()
                temp.rename(moved)
                temp.write_text("preserve")

        self.problem("delivery_file_changed", self.send, Hook(self.data, substitute))
        temp, = self.dest.iterdir()
        self.assertEqual(temp.read_text(), "preserve")
        self.assertFalse(self.final.exists())

    def test_directory_replacement_after_preview_and_between_source_blocks(self):
        identity = copy.validate(self.dest)
        old = self.root / "original"

        def replace(offset):
            if offset == copy.BLOCK:
                self.dest.rename(old)
                self.dest.mkdir(mode=0o700)

        self.problem("delivery_directory_changed", self.send, Hook(self.data, replace), identity=identity)
        self.problem("delivery_directory_changed", self.send, identity=identity)
        self.assertEqual(list(old.iterdir()), [])
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_mount_identity_parser_fails_closed_if_unavailable(self):
        with patch("builtins.open", mock_open(read_data=b"pos:\t0\nmnt_id:\t42\nino:\t101\n")):
            self.assertEqual(copy._mount_id(77), 42)
        for raw in (b"pos:\t0\n", b"mnt_id:\tnot-a-number\n"):
            with patch("builtins.open", mock_open(read_data=raw)):
                self.problem("nas_mount_unverifiable", copy._mount_id, 77)

    def test_unmounted_path_nested_mount_and_outside_target_are_rejected(self):
        ids = self.mount_ids()
        self.problem("nas_mount_mismatch", copy.validate, self.root, mount=self.mount)
        ids[self.dest.stat().st_ino] = 30
        self.problem("nas_mount_mismatch", self.send, mount=self.mount)
        ids.clear()
        self.problem("nas_mount_missing", self.send, mount=self.mount)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_mount_id_replacement_detected_even_when_directory_device_and_inode_match(self):
        ids = self.mount_ids()
        identity = copy.validate(self.dest, mount=self.mount)
        ids.update({key: 30 for key in ids})
        self.problem("nas_mount_changed", self.send, mount=self.mount, identity=identity)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_detach_while_copying_cleans_pinned_directory_and_never_writes_fallback(self):
        self.mount_ids()
        identity = copy.validate(self.dest, mount=self.mount)
        previous = self.root / "previous"

        def detach(offset):
            if offset == copy.BLOCK:
                self.mount.rename(previous)
                self.dest.mkdir(mode=0o700, parents=True)

        self.problem("nas_mount_missing", self.send, Hook(self.data, detach),
                     mount=self.mount, identity=identity)
        self.assertEqual(list((previous / "output").iterdir()), [])
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_detach_during_readback_stops_publication(self):
        ids = self.mount_ids()
        read = os.read

        def detach(fd, count):
            ids.clear()
            return read(fd, count)

        with patch.object(os, "read", side_effect=detach):
            self.problem("nas_mount_missing", self.send, mount=self.mount)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_uncertain_publication_rechecks_the_target_after_remount(self):
        ids = self.mount_ids()
        identity = copy.validate(self.dest, mount=self.mount)
        original = dict(ids)
        link = os.link

        def detach(*args, **kwargs):
            link(*args, **kwargs)
            ids.clear()

        with patch.object(os, "link", side_effect=detach):
            self.problem("nas_mount_missing", self.send, mount=self.mount, identity=identity)
        self.assertEqual(list(self.dest.iterdir()), [self.final])
        self.assertEqual(self.final.read_bytes(), self.data)
        ids.update(original)
        self.assertTrue(self.send(mount=self.mount, identity=identity)["existing"])
