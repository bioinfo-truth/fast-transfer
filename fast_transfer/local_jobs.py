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
from .intake import InputProblem, assess, load_manifest
from .space import BackendNeeds, SpaceGuard, preflight_workspace


# Private order intake keeps its stricter, independent limits.
LOCAL_FILES = 5000
LOCAL_BYTES = 16 * 1024**2


def assess_local(manifest):
    if isinstance(manifest, dict) and isinstance(manifest.get("files"), list):
        if len(manifest["files"]) > LOCAL_FILES:
            return {
                "status": "rejected",
                "reasons": ["too_many_local_files"],
                "files": [],
            }
    local_only = isinstance(manifest, dict) and manifest.get("schema_version") == 2
    return assess(manifest, max_files=LOCAL_FILES, local_only=local_only)


def local_manifest(path):
    return load_manifest(path, max_bytes=LOCAL_BYTES)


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
            return os.fstat(stream.fileno())
        finally:
            temp.unlink(missing_ok=True)


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        private(info)
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 2 * LOCAL_BYTES
        )
        return json.load(f)


def digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def validate_label(value):
    require(
        isinstance(value, str)
        and 1 <= len(value) <= 48
        and value == value.strip()
        and re.fullmatch(r"[\w][\w .+-]*", value)
        and value.isprintable(),
        "invalid_job_label",
    )
    return value


def check_spec(spec):
    require(isinstance(spec, dict) and spec.get("version") == 1)
    for key in ("timeout", "max_file_bytes"):
        require(type(spec.get(key)) is int and spec[key] > 0, "invalid_download_budget")
    require(spec["timeout"] <= 2**31 - 1, "invalid_download_budget")
    if "provenance" in spec:
        require(isinstance(spec["provenance"], dict))
    if "label" in spec:
        validate_label(spec["label"])
    report = assess_local(spec.get("manifest"))
    if report["status"] != "accepted":
        problem = InputProblem("intake_" + report["status"], report["status"])
        problem.intake_report = report
        raise problem
    entries = spec["manifest"]["files"]
    require(
        all(e["size"] <= spec["max_file_bytes"] for e in entries),
        "file_budget_exceeded",
    )
    if "transfer" in spec:
        from .local_routes import validate

        validate(spec["transfer"], entries)
    return entries


def submit(root, manifest, limit, timeout, *, label=None):
    return submit_manifest(root, local_manifest(manifest), limit, timeout, label=label)


def submit_manifest(
    root, manifest, limit, timeout, *, provenance=None, metadata=None, transfer=None, label=None
):
    spec = dict(
        version=1,
        nonce=secrets.token_hex(16),
        manifest=manifest,
        max_file_bytes=limit,
        timeout=timeout,
    )
    if label is not None:
        spec["label"] = label
    if transfer is not None:
        spec["transfer"] = transfer
    if provenance:
        spec["provenance"] = provenance
    entries = check_spec(spec)
    require(len(json.dumps(spec).encode()) <= 2 * LOCAL_BYTES, "manifest_too_large")
    preflight_workspace(root.parent)
    require(".ft" not in root.absolute().parts, "unsafe_local_job")
    state = dict(
        job_id=digest(spec),
        state="ready",
        active=None,
        current_bytes=0,
        results=[None] * len(entries),
    )
    # A failed metadata write must not reserve the destination or leave a
    # partly readable job. Stage privately on the same filesystem. A racing
    # writer that creates root first always wins, including an empty directory.
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".ft-submit-") as staging:
        meta = Path(staging) / ".ft"
        meta.mkdir(mode=0o700)
        (meta / "parts").mkdir(mode=0o700)
        SpaceGuard(
            {e["name"]: e["size"] for e in entries},
            meta / "parts",
            BackendNeeds.source_only(),
        ).check()
        if metadata is not None:
            save(meta / "metadata.json", metadata)
        save(meta / "spec.json", spec)
        save(meta / "state.json", state)
        root.mkdir(mode=0o700)
        with directory(root) as fd:
            current = os.fstat(fd)
            try:
                os.rename(meta, ".ft", dst_dir_fd=fd)
            except OSError:
                # Remove only our original, still-empty directory.
                try:
                    if os.path.samestat(root.lstat(), current):
                        root.rmdir()
                except OSError:
                    pass
                raise
            os.fsync(fd)
            require(os.path.samestat(root.lstat(), current), "job_identity_changed")
    parent = os.open(root.parent, os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    initial = view(entries, state)
    if label:
        initial["label"] = label
    return initial


class TransferProgress:
    """Per-attempt effective rate. Never credit bytes reread from a checkpoint."""

    def __init__(self, total, progress):
        self.total = total
        self.progress = progress
        self.started = time.monotonic()
        self.base = 0

    def __call__(self, count, *, force=False, restoring=False):
        now = time.monotonic()
        if restoring:
            self.base = count
            self.started = now
        elapsed = now - self.started
        rate = None
        if self.base < count < self.total and elapsed >= 0.25:
            value = int((count - self.base) / elapsed)
            if 0 < value < 2**60:
                rate = value
        self.progress(count, force=force, reading=restoring, rate=rate)


def view(entries, state):
    interrupted = state["state"] in ("interrupted", "cancel_pending")
    rows = []
    for i, (entry, result) in enumerate(zip(entries, state["results"])):
        phase = "pending"
        if i == state["active"]:
            phase = state["state"]
            if phase == "running":
                phase = "checking" if state.get("checking") else "downloading"
        elif result:
            phase = "failed" if "reason" in result else "verified"
        rows.append(
            dict(
                index=i,
                name=entry["name"],
                size=entry["size"],
                phase=phase,
                **(result or {}),
            )
        )
        stats = state.get("transfers", {}).get(str(i))
        if stats and phase == "verified":
            rows[-1]["transfer"] = stats
    verified = [r for r in rows if r["phase"] == "verified"]
    speed = {}
    if state["state"] == "running" and state.get("bytes_per_second"):
        rate = state["bytes_per_second"]
        left = entries[state["active"]]["size"] - state["current_bytes"]
        speed = dict(bytes_per_second=rate, eta_seconds=(left + rate - 1) // rate)
    return dict(
        **speed,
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
        active=None if interrupted else state["active"],
        interrupted_file=state["active"] if interrupted else None,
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
        self._checkpoint = None
        self.rate = None

    def label(self):
        try:
            label = read(self.meta / "label.json")
        except FileNotFoundError:
            return self.spec.get("label")
        except (OSError, ValueError, RecursionError, OverflowError):
            raise InputProblem("invalid_job_label", "manual_review") from None
        require(isinstance(label, dict) and label.get("job_id") == self.id, "invalid_job_label")
        return validate_label(label.get("label"))

    def checkpoint(self, row):
        # This is the worker's own state, published by atomic replacement. Reuse
        # it once under the lock, only while the exact private inode is current.
        # A pause, cancel, external edit or chmod forces full validation.
        info = save(self.path, row)
        self._checkpoint = (info, row) if row["state"] == "running" else None

    @contextmanager
    def locked(self, *, worker=False):
        # This short metadata lock is independent of the long-lived worker lock.
        with directory(self.meta) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            cached, self._checkpoint = self._checkpoint, None
            if worker and cached:
                info, previous = cached
                current = self.path.lstat()
                if (
                    os.path.samestat(info, current)
                    and current.st_ctime_ns == info.st_ctime_ns
                    and current.st_mtime_ns == info.st_mtime_ns
                    and current.st_size == info.st_size
                    and current.st_nlink == 1
                ):
                    private(current)
                    yield previous
                    return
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
            require(type(row.get("checking", False)) is bool)
            if "bytes_per_second" in row:
                rate = row["bytes_per_second"]
                require(
                    type(rate) is int
                    and 0 < rate < 2**60
                    and row["active"] is not None
                    and not row.get("checking")
                    and 0 < row["current_bytes"] < self.entries[row["active"]]["size"]
                )
            require(type(row.get("attempt", 0)) is int and row.get("attempt", 0) >= 0)
            if "receipts" in row:
                previous = row["receipts"]
                require(isinstance(previous, list) and len(previous) == len(self.entries))
                self.validate_receipts(previous, success_only=True)
            self.validate_receipts(row["results"])
            stats = row.get("transfers", {})
            require(isinstance(stats, dict) and len(stats) <= len(self.entries))
            for key, item in stats.items():
                require(
                    re.fullmatch("[0-9]{1,5}", key)
                    and int(key) < len(self.entries)
                    and isinstance(item, dict)
                    and item.keys() == {"route", "attempts", "elapsed_ms", "resumed_bytes"}
                    and item["route"] in ("primary", "mirror-1", "mirror-2", "mirror-3")
                    and all(
                        type(item[k]) is int and item[k] >= 0
                        for k in ("attempts", "elapsed_ms", "resumed_bytes")
                    )
                    and 1 <= item["attempts"] <= 6
                    and item["resumed_bytes"] <= self.entries[int(key)]["size"]
                )
            if row["state"] == "complete":
                require(all(r and "sha256" in r for r in row["results"]))
            yield row

    def validate_receipts(self, items, *, success_only=False):
        for entry, item in zip(self.entries, items):
            if item is None:
                continue
            require(isinstance(item, dict) and all(type(v) is str for v in item.values()))
            for key in ("sha256", "md5"):
                if entry.get(key) and key in item:
                    require(entry[key].lower() == item[key])
            require(
                (
                    not success_only
                    and item.keys() == {"reason"}
                    and re.fullmatch(r"[a-z0-9_-]{1,80}", str(item["reason"]))
                )
                or (
                    item.keys() == {"sha256", "md5"}
                    and re.fullmatch("[0-9a-f]{64}", str(item["sha256"]))
                    and re.fullmatch("[0-9a-f]{32}", str(item["md5"]))
                )
            )

    def control(self, action, *, include_attempt=False):
        with self.locked() as row, directory(self.parts) as worker:
            label = self.label()
            state = row["state"]
            idle = acquire(worker) or state not in ("running", "pausing", "cancelling")
            if action == "status":
                if idle and state in ("running", "pausing", "cancelling"):
                    row["state"] = "interrupted" if state != "cancelling" else "cancel_pending"
                snapshot = view(self.entries, row)
                if label:
                    snapshot["label"] = label
                if include_attempt:
                    snapshot["attempt"] = row.get("attempt", 0)
                return snapshot
            if action == "pause":
                require(
                    state in ("ready", "running", "paused", "pausing"),
                    "job_not_pausable",
                )
                if idle:
                    self.discard_active(row)
                row["state"] = "paused" if idle else "pausing"
            else:
                require(action == "cancel" and state != "complete", "job_not_cancellable")
                if idle:
                    self.discard_active(row)
                if idle and "transfer" in self.spec:
                    from .segments import clear

                    clear(self)
                row["state"] = "cancelled" if idle else "cancelling"
            save(self.path, row)
            return view(self.entries, row)

    def discard_active(self, row):
        # Only our private work directory can contain disposable partials.
        if row["active"] is not None:
            from .segments import recover

            entry = self.entries[row["active"]]
            if not recover(self, entry, keep=True):
                (self.parts / entry["name"]).unlink(missing_ok=True)
        row.update(active=None, current_bytes=0)
        row.pop("bytes_per_second", None)

    def execute(self, action, observe=None, *, started=None):
        allowed = {
            "run": ("ready",),
            "resume": ("paused", "running", "pausing"),
            "retry": ("partial", "failed", "complete"),
        }
        with directory(self.parts) as worker:
            with self.locked() as row:
                require(acquire(worker), "job_busy")
                self.label()
                require(row["state"] in allowed[action], "invalid_job_transition")
                try:
                    self.discard_active(row)
                except (OSError, InputProblem):
                    # A damaged interrupted file is rechecked below in its own
                    # slot. Never delete an unrelated stage or block siblings.
                    row.update(active=None, current_bytes=0)
                    row.pop("bytes_per_second", None)
                # Carry successful hashes across failed/paused rechecks, without
                # crediting any file until this attempt actually verifies it.
                receipts = row.setdefault("receipts", [None] * len(self.entries))
                for i, result in enumerate(row["results"]):
                    if result and "sha256" in result:
                        receipts[i] = result
                row.update(
                    state="running",
                    results=[None] * len(self.entries),
                    attempt=row.get("attempt", 0) + 1,
                )
                self.checkpoint(row)
            if started is not None:
                started()
            for index, entry in enumerate(self.entries):
                with self.locked(worker=True) as row:
                    if row["state"] != "running":
                        break
                    from .segments import recover

                    try:
                        resumable = "transfer" in self.spec and recover(self, entry, keep=True)
                        require(
                            resumable or not os.path.lexists(self.parts / entry["name"]),
                            "local_stage_conflict",
                        )
                    except (InputProblem, OSError) as exc:
                        code = exc.code if isinstance(exc, InputProblem) else "local_stage_conflict"
                        row["results"][index] = dict(reason=code)
                        self.checkpoint(row)
                        continue
                    previous = row["receipts"][index]
                    row.update(
                        active=index,
                        current_bytes=0,
                        checking=os.path.lexists(self.root / entry["name"]),
                    )
                    self.checkpoint(row)
                self.last_transfer = None
                try:
                    result = self.fetch(entry, previous, observe)
                except StopRequested:
                    break
                except InputProblem as exc:
                    result = dict(reason=exc.code)
                except (OSError, http.client.HTTPException):
                    result = dict(reason="local_io_or_network_failure")
                with self.locked(worker=True) as row:
                    row["results"][index] = result
                    if "sha256" in result:
                        row["receipts"][index] = None
                        if self.last_transfer:
                            row.setdefault("transfers", {})[str(index)] = self.last_transfer
                    row.update(active=None, current_bytes=0)
                    row.pop("bytes_per_second", None)
                    self.checkpoint(row)
            with self.locked(worker=True) as row:
                self.discard_active(row)
                count = sum(bool(r and "sha256" in r) for r in row["results"])
                if row["state"] == "cancelling" and "transfer" in self.spec:
                    from .segments import clear

                    clear(self)
                if row["state"] in ("pausing", "cancelling"):
                    row["state"] = "paused" if row["state"] == "pausing" else "cancelled"
                elif count == len(self.entries):
                    row["state"] = "complete"
                else:
                    row["state"] = "partial" if count else "failed"
                self.checkpoint(row)
                return view(self.entries, row)

    def fetch(self, entry, previous, observe):
        target = self.root / entry["name"]
        stage = self.parts / entry["name"]
        last = None

        def progress(n, *, force=False, reading=False, rate=None):
            nonlocal last
            now = time.monotonic()
            if not force and last is not None and now - last < 0.5 and n < entry["size"]:
                return
            with self.locked(worker=True) as row:
                if row["state"] != "running":
                    raise StopRequested
                row.update(current_bytes=n, checking=reading)
                if rate:
                    row["bytes_per_second"] = rate
                else:
                    row.pop("bytes_per_second", None)
                self.checkpoint(row)
            if observe:
                self.rate = rate
                observe(entry, n, row["active"], reading)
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
                    progress(f.tell(), reading=True)
                end = target.lstat()
                require(
                    os.path.samestat(info, end) and info.st_ctime_ns == end.st_ctime_ns,
                    "local_file_changed",
                )
            result = dict(md5=md5.hexdigest(), sha256=sha.hexdigest())
            for key, value in result.items():
                require(
                    not entry.get(key) or entry[key].lower() == value,
                    "local_file_conflict",
                )
                require(
                    not previous or key not in previous or previous[key] == value,
                    "local_file_conflict",
                )
            return result
        # Practice jobs never contact a source, even when a previous output
        # is missing on a later retry from the dashboard.
        if (self.spec.get("provenance") or {}).get("kind") == "demo":
            raise InputProblem("local_file_missing")
        if "transfer" in self.spec:
            from .local_routes import transfer

            result, self.last_transfer = transfer(self, entry, stage, progress)
        else:
            result = download_verified(
                entry,
                stage,
                self.spec["max_file_bytes"],
                timeout=self.spec["timeout"],
                progress=TransferProgress(entry["size"], progress),
                local_only=self.spec["manifest"]["schema_version"] == 2,
            )
        try:
            with self.locked(worker=True) as row:
                if row["state"] != "running":
                    raise StopRequested
                require(
                    not previous or all(previous[key] == result[key] for key in ("md5", "sha256")),
                    "local_file_conflict",
                )
                os.link(stage, target)
                with directory(self.root) as fd:
                    os.fsync(fd)
        finally:
            from .segments import marker, recover

            if os.path.lexists(marker(self, entry)):
                recover(self, entry)
            else:
                stage.unlink(missing_ok=True)
        return {key: result[key] for key in ("sha256", "md5")}
