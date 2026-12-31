"""Explicit local HTTPS jobs. The output directory is the durable job handle."""

from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import secrets
import tempfile
import time

from .download import download_verified
from .intake import InputProblem, load_manifest, require_accepted
from .space import BackendNeeds, SpaceGuard, SpaceProblem, preflight_workspace


class StopRequested(Exception):
    pass


def require(condition, code="invalid_local_job"):
    if not condition:
        raise InputProblem(code, "manual_review")


def private(info):
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "unsafe_local_job")


@contextmanager
def directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        private(os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def acquire(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(json.dumps(data, separators=(",", ":")).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            with directory(path.parent) as fd:
                os.fsync(fd)
        finally:
            temp.unlink(missing_ok=True)


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        private(info)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 8 * 1024**2)
        return json.load(f)


def digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def check_spec(spec):
    require(isinstance(spec, dict) and spec.get("version") == 1)
    for key in ("timeout", "max_file_bytes"):
        require(type(spec.get(key)) is int and spec[key] > 0, "invalid_download_budget")
    require(spec["timeout"] <= 2**31 - 1, "invalid_download_budget")
    entries = require_accepted(spec.get("manifest"))
    require(all(e["size"] <= spec["max_file_bytes"] for e in entries), "file_budget_exceeded")
    return entries


def submit(root, manifest, limit, timeout):
    spec = dict(
        version=1,
        nonce=secrets.token_hex(16),
        manifest=load_manifest(manifest),
        max_file_bytes=limit,
        timeout=timeout,
    )
    entries = check_spec(spec)
    preflight_workspace(root.parent)
    root.mkdir(mode=0o700)
    meta = root / ".ft"
    meta.mkdir(mode=0o700)
    (meta / "parts").mkdir(mode=0o700)
    try:
        SpaceGuard(
            {e["name"]: e["size"] for e in entries}, meta / "parts", BackendNeeds.source_only()
        ).check()
    except SpaceProblem:
        (meta / "parts").rmdir()
        meta.rmdir()
        root.rmdir()
        raise
    save(meta / "spec.json", spec)
    state = dict(
        job_id=digest(spec),
        state="ready",
        active=None,
        current_bytes=0,
        results=[None] * len(entries),
    )
    save(meta / "state.json", state)
    with directory(root) as fd:
        os.fsync(fd)
    parent = os.open(root.parent, os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    return view(entries, state)


def view(entries, state):
    rows = []
    for i, (entry, result) in enumerate(zip(entries, state["results"])):
        phase = "pending"
        if i == state["active"]:
            phase = "downloading" if state["state"] == "running" else state["state"]
        elif result:
            phase = "failed" if "reason" in result else "verified"
        rows.append(
            dict(index=i, name=entry["name"], size=entry["size"], phase=phase, **(result or {}))
        )
    verified = [r for r in rows if r["phase"] == "verified"]
    return dict(
        schema_version=1,
        job_id=state["job_id"],
        state=state["state"],
        files=rows,
        completed=len(verified),
        total=len(entries),
        failed=sum("reason" in r for r in rows),
        verified_bytes=sum(r["size"] for r in verified),
        total_bytes=sum(r["size"] for r in rows),
        current_bytes=state["current_bytes"],
        active=state["active"],
    )


class Job:
    def __init__(self, root):
        self.root = root
        self.meta = root / ".ft"
        self.parts = self.meta / "parts"
        self.path = self.meta / "state.json"
        with directory(root), directory(self.meta), directory(self.parts):
            self.spec = read(self.meta / "spec.json")
        self.entries = check_spec(self.spec)
        self.id = digest(self.spec)

    @contextmanager
    def locked(self):
        # This short metadata lock is independent of the long-lived worker lock.
        with directory(self.meta) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            row = read(self.path)
            require(isinstance(row, dict) and row.get("job_id") == self.id)
            require(
                row.get("state")
                in (
                    "ready",
                    "running",
                    "pausing",
                    "paused",
                    "cancelling",
                    "cancelled",
                    "failed",
                    "partial",
                    "complete",
                )
            )
            require(type(row.get("current_bytes")) is int and row["current_bytes"] >= 0)
            require(
                "active" in row
                and (
                    row["active"] is None
                    or type(row["active"]) is int
                    and 0 <= row["active"] < len(self.entries)
                )
            )
            require(
                isinstance(row.get("results"), list) and len(row["results"]) == len(self.entries)
            )
            if row["active"] is not None:
                require(row["state"] in ("running", "pausing", "cancelling"))
                require(row["current_bytes"] <= self.entries[row["active"]]["size"])
                require(row["results"][row["active"]] is None)
            else:
                require(row["current_bytes"] == 0)
            for entry, item in zip(self.entries, row["results"]):
                if item is None:
                    continue
                require(isinstance(item, dict) and all(type(v) is str for v in item.values()))
                for key in ("sha256", "md5"):
                    if entry.get(key) and key in item:
                        require(entry[key].lower() == item[key])
                require(
                    (
                        item.keys() == {"reason"}
                        and re.fullmatch(r"[a-z0-9_-]{1,80}", str(item["reason"]))
                    )
                    or (
                        item.keys() == {"sha256", "md5"}
                        and re.fullmatch("[0-9a-f]{64}", str(item["sha256"]))
                        and re.fullmatch("[0-9a-f]{32}", str(item["md5"]))
                    )
                )
            if row["state"] == "complete":
                require(all(r and "sha256" in r for r in row["results"]))
            yield row

    def control(self, action):
        with self.locked() as row, directory(self.parts) as worker:
            state = row["state"]
            idle = acquire(worker) or state not in ("running", "pausing", "cancelling")
            if action == "status":
                if idle and state in ("running", "pausing", "cancelling"):
                    row["state"] = "interrupted" if state != "cancelling" else "cancel_pending"
                return view(self.entries, row)
            if action == "pause":
                require(state in ("ready", "running", "paused", "pausing"), "job_not_pausable")
                if idle:
                    self.discard_active(row)
                row["state"] = "paused" if idle else "pausing"
            else:
                require(action == "cancel" and state != "complete", "job_not_cancellable")
                if idle:
                    self.discard_active(row)
                row["state"] = "cancelled" if idle else "cancelling"
            save(self.path, row)
            return view(self.entries, row)

    def discard_active(self, row):
        # Only our private work directory can contain disposable partials.
        if row["active"] is not None:
            stage = self.parts / self.entries[row["active"]]["name"]
            stage.unlink(missing_ok=True)
        row.update(active=None, current_bytes=0)

    def execute(self, action, observe=None):
        allowed = {
            "run": ("ready",),
            "resume": ("paused", "running", "pausing"),
            "retry": ("partial", "failed", "complete"),
        }
        with directory(self.parts) as worker:
            with self.locked() as row:
                require(acquire(worker), "job_busy")
                require(row["state"] in allowed[action], "invalid_job_transition")
                self.discard_active(row)
                row["state"] = "running"
                save(self.path, row)
            for index, entry in enumerate(self.entries):
                with self.locked() as row:
                    if row["state"] != "running":
                        break
                    require(not os.path.lexists(self.parts / entry["name"]), "local_stage_conflict")
                    previous = row["results"][index]
                    row.update(active=index, current_bytes=0)
                    row["results"][index] = None
                    save(self.path, row)
                try:
                    result = self.fetch(entry, previous, observe)
                except StopRequested:
                    break
                except InputProblem as exc:
                    result = dict(reason=exc.code)
                except (OSError, http.client.HTTPException):
                    result = dict(reason="local_io_or_network_failure")
                with self.locked() as row:
                    row["results"][index] = result
                    row.update(active=None, current_bytes=0)
                    save(self.path, row)
            with self.locked() as row:
                self.discard_active(row)
                count = sum(bool(r and "sha256" in r) for r in row["results"])
                if row["state"] in ("pausing", "cancelling"):
                    row["state"] = "paused" if row["state"] == "pausing" else "cancelled"
                elif count == len(self.entries):
                    row["state"] = "complete"
                else:
                    row["state"] = "partial" if count else "failed"
                save(self.path, row)
                return view(self.entries, row)

    def fetch(self, entry, previous, observe):
        target = self.root / entry["name"]
        stage = self.parts / entry["name"]
        last = None

        def progress(n):
            nonlocal last
            now = time.monotonic()
            if last is not None and now - last < 0.5 and n < entry["size"]:
                return
            with self.locked() as row:
                if row["state"] != "running":
                    raise StopRequested
                row["current_bytes"] = n
                save(self.path, row)
            if observe:
                observe(entry, n, row["active"], target.exists())
            last = now

        # A crash can leave a published file without its receipt. Rehash it
        # before crediting it. A mismatched destination always stays untouched.
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            pass
        else:
            md5, sha = hashlib.md5(), hashlib.sha256()
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                private(info)
                require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and info.st_size == entry["size"],
                    "local_file_conflict",
                )
                while block := f.read(1024**2):
                    md5.update(block)
                    sha.update(block)
                    progress(f.tell())
                end = target.lstat()
                require(
                    os.path.samestat(info, end) and info.st_ctime_ns == end.st_ctime_ns,
                    "local_file_changed",
                )
            result = dict(md5=md5.hexdigest(), sha256=sha.hexdigest())
            for key, value in result.items():
                require(not entry.get(key) or entry[key].lower() == value, "local_file_conflict")
                require(
                    not previous or key not in previous or previous[key] == value,
                    "local_file_conflict",
                )
            return result
        result = download_verified(
            entry,
            stage,
            self.spec["max_file_bytes"],
            timeout=self.spec["timeout"],
            progress=progress,
        )
        try:
            with self.locked() as row:
                if row["state"] != "running":
                    raise StopRequested
                os.link(stage, target)
                with directory(self.root) as fd:
                    os.fsync(fd)
        finally:
            stage.unlink(missing_ok=True)
        return {key: result[key] for key in ("sha256", "md5")}


def add_parser(sub, common):
    parser = sub.add_parser("local", parents=[common], help="manage a local manifest job")
    commands = parser.add_subparsers(dest="action", required=True)
    submit_cmd = commands.add_parser("submit", parents=[common], help="validate and save offline")
    submit_cmd.add_argument("manifest", type=Path, metavar="MANIFEST")
    submit_cmd.add_argument("-o", "--output-dir", type=Path, required=True, metavar="DIR")
    submit_cmd.add_argument("--max-file-bytes", type=int, default=1024**3)
    submit_cmd.add_argument("--timeout", type=int, default=1800, help="seconds per file")
    for name, hint in [
        ("run", "start a ready job in the foreground"),
        ("status", "read one snapshot without network access"),
        ("pause", "request a stop at the next checkpoint"),
        ("resume", "run a paused or interrupted job"),
        ("retry", "recheck results and fetch missing files"),
        ("cancel", "stop and keep verified files"),
    ]:
        cmd = commands.add_parser(name, parents=[common], help=hint)
        cmd.add_argument("output_dir", type=Path, metavar="DIR")


def command(args, display, size):
    action = args.action
    if action == "submit":
        row = submit(args.output_dir, args.manifest, args.max_file_bytes, args.timeout)
    else:
        job = Job(args.output_dir)
        if action in ("status", "pause", "cancel"):
            row = job.control(action)
        else:

            def render(entry, n, index, checking):
                verb = "Checking" if checking else "Downloading"
                label = f"{verb}  {index + 1}/{len(job.entries)}  {entry['name']}"
                display.frame(
                    [
                        display.title(label[: display.width - 22]),
                        "   " + display.bar(n, entry["size"], display.width - 6),
                        f"   {size(n)} / {size(entry['size'])}   {100 * n // entry['size']}%",
                    ]
                )

            row = job.execute(action, render if display.live else None)
    if display.json:
        print(json.dumps(row), flush=True)
    else:
        done, total = row["completed"], row["total"]
        lines = [
            display.title("Local  /  " + row["state"].upper()),
            f"   {done}/{total} verified    {size(row['verified_bytes'])} / {size(row['total_bytes'])}",
            "   " + display.bar(row["verified_bytes"], row["total_bytes"], display.width - 6),
        ]
        for item in row["files"]:
            if item["index"] == row["active"]:
                lines.append(
                    f"   {item['name']}    {size(row['current_bytes'])} / {size(item['size'])}"
                )
            if "reason" in item:
                lines.append(f"   {item['name']}    {item['reason']}")
        display.frame(lines)
    return 2 if action in ("run", "resume", "retry") and row["state"] != "complete" else 0
