"""User-local index, read-only monitoring and detached CLI workers on Linux."""

import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

from .local_jobs import Job, InputProblem, directory, read, require, save, submit

ACTIVE = {"running", "pausing", "cancelling"}


def index_root(create=False):
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    require(state.is_absolute(), "invalid_state_home")
    root = state / "fast-transfer" / "local-jobs"
    require(not root.parent.is_symlink(), "unsafe_index")
    if create:
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.mkdir(mode=0o700, exist_ok=True)
    return root


def register(job):
    root = index_root(create=True)
    with directory(root):
        path = job.root.resolve(strict=True)
        require(Job(path).id == job.id, "job_identity_changed")
        save(root / (job.id + ".json"), dict(job_id=job.id, directory=str(path)))


def registered_ids():
    root = index_root()
    if not os.path.lexists(root):
        return []
    with directory(root):
        return sorted(p.stem for p in root.iterdir() if re.fullmatch("[a-f0-9]{64}\\.json", p.name))


def indexed(job_id):
    require(
        isinstance(job_id, str) and re.fullmatch("[a-f0-9]{64}", job_id),
        "invalid_job_id",
    )
    root = index_root()
    with directory(root):
        info = read(root / (job_id + ".json"))
    require(
        isinstance(info, dict)
        and info.get("job_id") == job_id
        and isinstance(info.get("directory"), str)
        and Path(info["directory"]).is_absolute(),
        "invalid_job_index",
    )
    job = Job(Path(info["directory"]))
    require(job.id == job_id, "job_identity_changed")
    return job


def resolve(handle, *, repair_label=False):
    job = _resolve(handle)
    if not repair_label:
        job.label()
    return job


def _resolve(handle):
    # '@' avoids interpreting a user directory named like a short ID as an order.
    if not handle.startswith("@"):
        return Job(Path(handle))
    prefix = handle[1:]
    require(re.fullmatch("[a-f0-9]{8,64}", prefix), "invalid_job_id")
    matches = [key for key in registered_ids() if key.startswith(prefix)]
    require(matches, "unknown_job_id")
    require(len(matches) == 1, "ambiguous_job_id")
    return indexed(matches[0])


def overview(ids=None, *, include_attempt=False):
    rows = []
    for key in registered_ids() if ids is None else ids:
        try:
            job = indexed(key)
            snapshot = (
                job.control("status", include_attempt=True)
                if include_attempt
                else job.control("status")
            )
            files = snapshot.pop("files")
            i = snapshot["active"]
            snapshot["active_name"] = files[i]["name"] if i is not None else None
            snapshot["active_phase"] = files[i]["phase"] if i is not None else None
            snapshot["active_size"] = files[i]["size"] if i is not None else None
            if "label" in snapshot:
                snapshot["custom_label"] = True
            else:
                snapshot["label"] = files[0]["name"]
            rows.append(snapshot)
        except (OSError, ValueError, RecursionError, OverflowError):
            # Stale entries are visible but never rebound to a replacement directory.
            rows.append(dict(job_id=key, state="unavailable"))
    return dict(schema_version=1, jobs=rows)


def worker(path, expected, action, fd):
    """Signal success only after the durable running transition under the worker lock."""

    def signal(code):
        nonlocal fd
        if fd is not None:
            try:
                os.write(fd, code.encode("ascii"))
            finally:
                os.close(fd)
                fd = None

    try:
        job = Job(Path(path))
        require(job.id == expected, "job_identity_changed")
        job.execute(action, started=lambda: signal("started"))
    except InputProblem as exc:
        signal(exc.code)
    except (OSError, ValueError, RecursionError, OverflowError):
        signal("worker_start_failed")


def background(job, action):
    # __file__ points inside the zipapp or the checkout. Neither needs cwd/PYTHONPATH.
    source = str(Path(__file__).absolute().parents[1])
    program = (
        "import sys;sys.path.insert(0,sys.argv[1]);"
        "from fast_transfer.local_control import worker;"
        "worker(sys.argv[2],sys.argv[3],sys.argv[4],int(sys.argv[5]))"
    )
    reader, writer = os.pipe()
    try:
        try:
            frozen = getattr(sys, "frozen", False)
            launcher = (
                [sys.executable, "__ft_worker"]
                if frozen
                else [sys.executable or "/proc/self/exe", "-ISB", "-c", program, source]
            )
            proc = subprocess.Popen(
                [*launcher, str(job.root.absolute()), job.id, action, str(writer)],
                start_new_session=True,
                pass_fds=(writer,),
                cwd="/",
                env={
                    "PYINSTALLER_RESET_ENVIRONMENT": "1",
                    **{
                        k: os.environ[k]
                        for k in ("PATH", "HOME", "LANG", "TMPDIR", "SSL_CERT_DIR", "SSL_CERT_FILE")
                        if k in os.environ
                    },
                },
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            os.close(writer)
        if not select.select([reader], [], [], 10)[0]:
            raise InputProblem("background_start_unknown", "manual_review")
        code = os.read(reader, 128).decode("ascii")
        if code != "started":
            proc.poll()
            raise InputProblem(code or "worker_start_failed", "manual_review")
        return dict(schema_version=1, job_id=job.id, state="started", background=True)
    finally:
        os.close(reader)


def show_list(result, display, size):
    if display.json:
        print(json.dumps(result), flush=True)
        return
    rows = result["jobs"]
    lines = [
        display.title(f"Local jobs  /  {len(rows)}"),
        "",
        "   JOB             STATE            FILES     VERIFIED",
    ]
    # The IDs are sorted, so only the two neighbors can share the longest prefix.
    ids = [item["job_id"] for item in rows]
    for index, item in enumerate(rows):
        key = item["job_id"]
        width = 12
        neighbors = ids[max(0, index - 1) : index] + ids[index + 1 : index + 2]
        while width < 64 and any(i.startswith(key[:width]) for i in neighbors):
            width += 1
        text = f"   @{key[:width]:<14} {item['state']:<16}"
        if "total" in item:
            text += f"{item['completed']:>4}/{item['total']:<4}"
            verified = f"{size(item['verified_bytes'])} / {size(item['total_bytes'])}"
            if not display.live or len(text) + 2 + len(verified) <= display.width:
                text += "  " + verified
                verified = ""
            lines.append(text.rstrip())
            if verified:
                lines.append("      Verified  " + verified)
            if item["active"] is not None:
                detail = f"      #{item['active'] + 1}  {size(item['current_bytes'])} / {size(item['active_size'])}  {item['active_name']}"
            else:
                detail = "      " + item["label"]
                if item["total"] > 1 and not item.get("custom_label"):
                    detail += f"  +{item['total'] - 1} files"
            if display.live:
                from .local_board import shorten

                detail = shorten(detail, display.width)
            lines.append(detail)
            if item.get("bytes_per_second"):
                lines.append("      " + rate_line(item, size))
        else:
            lines.append(text.rstrip())
    if not rows:
        lines.append("   No registered jobs. Try local submit MANIFEST -o DIR")
        lines.append(f"   Practice offline  {display.program} demo --local -o practice")
    display.frame(lines)


def monitor(snapshot, show, watch, interval):
    previous = None
    while True:
        result = snapshot()
        if result != previous:
            show(result)
            previous = result
        if not watch or not any(item["state"] in ACTIVE for item in result.get("jobs", [result])):
            return 0
        time.sleep(interval)


def watch_options(parser):
    parser.add_argument(
        "--watch", action="store_true", help="show changes until no worker is active"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=2,
        metavar="SECONDS",
        help="poll interval (default 2)",
    )


def add_parser(sub, common):
    parser = sub.add_parser("local", parents=[common], help="manage a local manifest job")
    commands = parser.add_subparsers(dest="action", required=True)
    from . import local_board, local_report

    local_board.add_parser(commands, common)
    local_report.add_parser(commands, common)
    deliveries = commands.add_parser(
        "deliveries", parents=[common], help="show saved delivery summaries"
    )
    deliveries.add_argument("handle", metavar="DIR|@ID")
    submit_cmd = commands.add_parser("submit", parents=[common], help="validate and save offline")
    rename = commands.add_parser(
        "label", parents=[common], help="name a local job for list, TUI and web"
    )
    rename.add_argument("handle", metavar="DIR|@ID")
    rename.add_argument("label", metavar="NAME")
    submit_cmd.add_argument("--label", metavar="NAME", help="short local display name")
    submit_cmd.add_argument("manifest", type=Path, metavar="MANIFEST")
    submit_cmd.add_argument("-o", "--output-dir", type=Path, required=True, metavar="DIR")
    submit_cmd.add_argument("--max-file-bytes", type=int, default=1024**3)
    submit_cmd.add_argument("--timeout", type=int, default=1800, help="seconds per file")
    listing = commands.add_parser("list", parents=[common], help="show registered local jobs")
    watch_options(listing)
    link = commands.add_parser("register", parents=[common], help="index an existing local job")
    link.add_argument("output_dir", type=Path, metavar="DIR")
    for name, hint in [
        ("run", "start a ready job in the foreground"),
        ("status", "read one snapshot without network access"),
        ("pause", "request a stop at the next checkpoint"),
        ("resume", "run a paused or interrupted job"),
        ("retry", "recheck results and fetch missing files"),
        ("cancel", "stop and keep verified files"),
    ]:
        cmd = commands.add_parser(name, parents=[common], help=hint)
        cmd.add_argument("handle", metavar="DIR|@ID")
        if name == "status":
            watch_options(cmd)
        if name == "cancel":
            cmd.add_argument(
                "--yes",
                "-y",
                action="store_true",
                help="skip confirmation (prompt only on an interactive non-JSON terminal)",
            )
        if name in ("run", "resume", "retry"):
            cmd.add_argument(
                "--background",
                "-b",
                action="store_true",
                help="start a detached local worker",
            )


def command(args, display, size):
    action = args.action
    if action == "label":
        from .local_jobs import validate_label

        job = resolve(args.handle, repair_label=True)
        with job.locked():
            save(job.meta / "label.json", dict(job_id=job.id, label=validate_label(args.label)))
        show_job(job.control("status"), display, size)
        return 0
    if action == "deliveries":
        from . import local_delivery

        return local_delivery.command(args, display, size)
    if action in ("verify", "report"):
        from . import local_report

        return local_report.command(args, display, size)
    if action == "tui":
        from . import local_board

        return local_board.command(args, display, size)
    if action in ("list", "status"):
        require(1 <= args.interval <= 86400, "invalid_watch_interval")
        if action == "list":
            return monitor(
                overview,
                lambda result: show_list(result, display, size),
                args.watch,
                args.interval,
            )
        job = resolve(args.handle)
        return monitor(
            lambda: job.control("status"),
            lambda row: show_job(row, display, size),
            args.watch,
            args.interval,
        )
    if action == "submit":
        row = submit(
            args.output_dir, args.manifest, args.max_file_bytes, args.timeout, label=args.label
        )
        try:
            register(Job(args.output_dir))
        except (OSError, ValueError):
            # A new job still belongs to the caller even if the optional index is unavailable.
            row["warning"] = "registration_failed"
    elif action == "register":
        job = Job(args.output_dir)
        row = job.control("status")
        register(job)
    else:
        job = resolve(args.handle)
        if action in ("pause", "cancel"):
            if action == "cancel" and not args.yes and not display.json and sys.stdin.isatty():
                try:
                    answer = input(
                        f"Cancel @{job.id[:12]} permanently? Verified files stay. [y/N] "
                    )
                except EOFError:
                    answer = ""
                require(answer.lower() in ("y", "yes"), "confirmation_required")
            row = job.control(action)
        elif args.background:
            result = background(job, action)
            if display.json:
                print(json.dumps(result), flush=True)
            else:
                print(display.title("Background worker started") + "  @" + job.id[:12])
                print(f"   Watch  {display.program} local status @{job.id[:12]} --watch")
            return 0
        else:
            return foreground(job, action, display, size)
    show_job(row, display, size)
    return 0


def rate_line(row, size):
    seconds = row["eta_seconds"]
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    interval = f"{hours}h {minutes:02}m" if hours else f"{minutes:02}:{seconds:02}"
    return f"{size(row['bytes_per_second'])}/s   File ETA {interval}"


def foreground(job, action, display, size, *, warning=None):
    def render(entry, n, index, checking):
        verb = "Checking" if checking else "Downloading"
        label = f"{verb}  {index + 1}/{len(job.entries)}  {entry['name']}"
        lines = [
            display.title(label[: display.width - 22]),
            "   " + display.bar(n, entry["size"], display.width - 6),
            f"   {size(n)} / {size(entry['size'])}   {100 * n // entry['size']}%",
        ]
        if job.rate:
            left = (entry["size"] - n + job.rate - 1) // job.rate
            lines.append("   " + rate_line(dict(bytes_per_second=job.rate, eta_seconds=left), size))
        display.frame(lines)

    row = job.execute(action, render if display.live else None)
    if warning:
        row["warning"] = warning
    show_job(row, display, size)
    return 0 if row["state"] == "complete" else 2


def show_job(row, display, size):
    if display.json:
        print(json.dumps(row), flush=True)
    else:
        done, total = row["completed"], row["total"]
        lines = [
            display.title("Local  /  " + row["state"].upper()) + "  @" + row["job_id"][:12],
            f"   {done}/{total} verified    {size(row['verified_bytes'])} / {size(row['total_bytes'])}",
            "   " + display.bar(row["verified_bytes"], row["total_bytes"], display.width - 6),
        ]
        if row.get("label"):
            lines.insert(1, "   " + row["label"])
        if row.get("bytes_per_second"):
            lines.append("   " + rate_line(row, size))
        if row.get("warning"):
            lines.append(
                "   Job saved. Index unavailable. Use its directory or local register DIR."
            )
        handle = "DIR" if row.get("warning") else "@" + row["job_id"][:12]
        commands = {
            "complete": ("Review recorded results", f"report {handle}"),
            "ready": ("Saved offline. Download has not started.", f"run {handle} -b"),
            "running": ("In progress", f"status {handle} --watch"),
            "paused": ("Paused", f"resume {handle} -b"),
            "interrupted": ("Worker stopped", f"resume {handle} -b"),
            "cancel_pending": ("Finish cancellation", f"cancel {handle}"),
            "partial": ("Recheck and recover missing files", f"retry {handle} -b"),
            "failed": ("Resolve the errors and retry", f"retry {handle} -b"),
        }
        if any(file.get("reason") == "local_file_conflict" for file in row["files"]):
            lines.append("   Inspect conflicting files and move them aside before retrying.")
        if row["state"] in commands:
            hint, cmd = commands[row["state"]]
            lines.extend(["   " + hint, f"   {display.program} local {cmd}"])
        if row.get("failed"):
            lines.append(f"   {row['failed']} failed")
        for item in row["files"]:
            if item["index"] == row["active"]:
                lines.append(
                    f"   {item['phase']}  {item['name']}    {size(row['current_bytes'])} / {size(item['size'])}"
                )
            if "reason" in item:
                lines.append(f"   {item['name']}    {item['reason']}")
        display.frame(lines)
