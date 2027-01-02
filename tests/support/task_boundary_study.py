"""Opt-in Task study: real files and SDK, synthetic disk-backed service, no network."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import traceback
import unittest
import urllib.parse

import test_task_upload as fixture
from fast_transfer.intake import InputProblem
from fast_transfer.space import MARGIN, RESERVE
from fast_transfer.task_cleanup import cleanup_file

ROOT = Path(__file__).resolve().parents[2]
PART = 4 * 1024**2
NAME = "study.bin"


def payload(index):
    return index.to_bytes(4, "little") * (PART // 4)


def allocated(path):
    return path.stat().st_blocks * 512


class DiskAPI(fixture.MemoryAPI):
    """Only the synthetic service sees the uploaded copy. Never read the Task source."""

    def __init__(self, cloud, dest):
        super().__init__(cloud)
        self.dest = dest
        self.read_bytes = 0

    def exchange(self, req):
        req.validate()
        c = self.cloud
        p = req.params
        if req.purpose == "upload":
            row = c.sessions[p["uploadid"]]
            n = int(p["partseq"])
            body = req.body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            md5 = hashlib.md5(body).hexdigest()
            if len(body) != PART or md5 != row["hashes"][n] or body != payload(n):
                raise AssertionError("unexpected multipart contents")
            if shutil.disk_usage(self.dest.parent).free < RESERVE + MARGIN + PART:
                raise AssertionError("fixture disk reserve")
            with self.dest.open("ab") as out:
                if out.tell() != n * PART:
                    raise AssertionError("replayed or out of order part")
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            c.events.append(f"part:{n}")
            return fixture.reply({"md5": md5})
        if p.get("method") == "create":
            form = dict(urllib.parse.parse_qsl(req.body.decode("ascii"), strict_parsing=True))
            if form["isdir"] == "0":
                row = c.sessions[form["uploadid"]]
                if (
                    json.loads(form["block_list"]) != row["hashes"]
                    or form["path"] != row["path"]
                    or int(form["size"]) != row["size"]
                    or row["size"] != self.dest.stat().st_size
                ):
                    raise AssertionError("commit mismatch")
                c.events.append("commit")
                fid = c.add(row["path"], row["size"], 0)
                return fixture.reply(
                    dict(errno=0, fs_id=fid, path=row["path"], size=row["size"], isdir=0)
                )
        if req.purpose == "readback":
            fid = int(req.url.rsplit("/", 1)[1])
            size = c.rows[fid]["size"]
            c.events.append("readback")
            stream = self.dest.open("rb")

            def read(length):
                chunk = stream.read(length)
                self.read_bytes += len(chunk)
                if chunk and c.corrupt_readback and self.read_bytes == size:
                    return chunk[:-1] + bytes([chunk[-1] ^ 1])
                return chunk

            return fixture.HTTPReply(
                200, [("Content-Length", str(size))], read, stream.close, time.monotonic() + 300
            )
        return super().exchange(req)


class Boundary(unittest.TestCase):
    def exercise(self, count):
        size = count * PART
        self.assertGreater(shutil.disk_usage(ROOT).free, size * 2 + RESERVE + MARGIN + 1024**3)
        tmp = tempfile.TemporaryDirectory(prefix="ft-task-study-", dir=ROOT)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        guard = root / "guard.py"
        guard.write_bytes(fixture.GUARD.read_bytes())
        guard.chmod(0o600)
        codec = fixture.SDKRequestEncoder(
            fixture.HELPER, fixture.sha(fixture.HELPER), guard, fixture.sha(guard)
        )
        manifest = json.loads((ROOT / "examples/ncbi-ecoli/manifest.json").read_bytes())
        entry = manifest["files"][0]
        manifest["files"] = [entry]
        entry.pop("sha256", None)
        entry.update(name=NAME, size=size, md5="0" * 32)
        if count == 1024:
            entry["size"] += 1
            with self.assertRaisesRegex(InputProblem, "task_transfer_limits_invalid"):
                fixture.Task.create(root, manifest, max_file_bytes=size + PART)
            entry["size"] = size
            with self.assertRaisesRegex(InputProblem, "task_transfer_limits_invalid"):
                fixture.Task.create(root, manifest)
        md5, sha = hashlib.md5(), hashlib.sha256()
        for i in range(count):
            block = payload(i)
            md5.update(block)
            sha.update(block)
        entry.update(md5=md5.hexdigest(), sha256=sha.hexdigest())
        task = fixture.Task.create(root, manifest, max_file_bytes=size)

        def download(entry, path, limit, *, space_guard, timeout):
            self.assertEqual(limit, size)
            with path.open("xb") as f:
                os.fchmod(f.fileno(), 0o600)
                for i in range(count):
                    space_guard.check("download", growth={"source": PART})
                    f.write(payload(i))
                    f.flush()
                os.fsync(f.fileno())
            return dict(bytes=size, md5=entry["md5"], sha256=entry["sha256"])

        task.next_source(downloader=download)
        source = task.source_path(0, entry)
        dest = root / "service.bin"
        snapshot = root / "service.json"
        cloud = fixture.Cloud({NAME: None})
        ledger = task.root / "task.sqlite3"

        def factory(target, identity, limits, app):
            self.api = DiskAPI(cloud, dest)
            return fixture.TaskProtocol(
                self.api, app, target, fixture.ACCOUNT, limits, codec, test_mode=True
            )

        def checkpoint(op, part):
            if op == "part" and part == count - 2:
                # Persist only service metadata, independent of the Task database.
                rows = [{k: v for k, v in r.items() if k != "data"} for r in cloud.rows.values()]
                snapshot.write_text(
                    json.dumps(dict(rows=rows, sessions=cloud.sessions, events=cloud.events))
                )
                os._exit(79)

        pid = os.fork()
        if not pid:
            try:
                fixture.run_next(
                    task, factory, fixture.ACCOUNT, timeout=900, checkpoint_hook=checkpoint
                )
            except BaseException:
                traceback.print_exc()
            os._exit(1)
        sqlite_peak = 0
        while True:
            used = 0
            for path in task.root.glob("task.sqlite3*"):
                try:
                    used += allocated(path)
                except FileNotFoundError:
                    pass  # SQLite may have unlinked a rollback journal.
            sqlite_peak = max(sqlite_peak, used)
            done, status, usage = os.wait4(pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.05)
        self.assertEqual(os.waitstatus_to_exitcode(status), 79)
        self.assertEqual(dest.stat().st_size, size - PART)
        state = json.loads(snapshot.read_bytes())
        cloud.sessions = state["sessions"]
        cloud.events = state["events"]
        for row in state["rows"]:
            self.assertEqual(cloud.add(row["path"], row["size"], row["isdir"]), row["fs_id"])
        self.assertEqual(len(cloud.sessions), 1)
        task = fixture.Task(root, task.job_id)
        with task.locked() as db:
            parts = [
                r[0]
                for r in db.execute(
                    "SELECT part FROM operations WHERE operation='part' AND outcome='confirmed' ORDER BY part"
                )
            ]
            self.assertEqual(parts, list(range(count - 1)))
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM operations WHERE outcome='unknown' OR operation='commit'"
                ).fetchone()
            )
        events = len(cloud.events)
        cloud.corrupt_readback = True
        with self.assertRaisesRegex(fixture.StageFailure, "readback_hash_or_length_mismatch"):
            fixture.run_next(task, factory, fixture.ACCOUNT, timeout=900)
        self.assertEqual(self.api.read_bytes, size)
        with task.locked() as db:
            self.assertFalse(db.execute("SELECT 1 FROM verifications").fetchone())
            self.assertEqual(task.file_row(db, 0)["phase"], "uploading")
        with self.assertRaisesRegex(InputProblem, "cleanup_real_verification_required"):
            cleanup_file(task, 0)
        self.assertEqual(source.stat().st_size, size)
        cloud.corrupt_readback = False
        result = fixture.run_next(task, factory, fixture.ACCOUNT, timeout=900, readback_only=True)
        self.assertEqual(result["status"], "test_cloud_verified")
        self.assertFalse(result["cloud_verified"] or result["delivered"])
        self.assertEqual(
            [e for e in cloud.events[events:] if e.startswith("part:")], [f"part:{count - 1}"]
        )
        self.assertEqual(cloud.events.count("readback"), 2)
        for event in ("precreate", "commit", "directory"):
            self.assertEqual(cloud.events.count(event), 1)
        self.assertEqual(self.api.read_bytes, size)
        with task.locked() as db:
            receipt = json.loads(
                db.execute("SELECT receipt FROM verifications WHERE idx=0").fetchone()[0]
            )
            for key in ("md5", "sha256"):
                self.assertEqual(receipt[key], entry[key])
        with self.assertRaisesRegex(InputProblem, "cleanup_real_verification_required"):
            cleanup_file(task, 0)
        self.assertEqual(source.stat().st_size, size)
        print(
            "TASK_STUDY",
            json.dumps(
                dict(
                    schema="task-boundary-v1",
                    source_bytes=size,
                    corrupt_tail_rejected=True,
                    readback_attempts=cloud.events.count("readback"),
                    merge_calls=cloud.events.count("commit"),
                    sqlite_upload_sample_peak_bytes=sqlite_peak,
                    part_bytes=PART,
                    confirmed_before_exit=len(parts),
                    resumed_parts=[count - 1],
                    readback_bytes=self.api.read_bytes,
                    source_allocated_bytes=allocated(source),
                    service_allocated_bytes=allocated(dest),
                    sqlite_allocated_bytes=allocated(ledger),
                    worker_max_rss_kib=usage.ru_maxrss,
                    md5=entry["md5"],
                    sha256=entry["sha256"],
                    cloud_verified=False,
                    delivered=False,
                ),
                sort_keys=True,
            ),
            flush=True,
        )

    def test_full(self):
        self.exercise(1024)

    def test_smoke(self):
        self.exercise(3)
