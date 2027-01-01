"""A local job dashboard. Only an explicitly confirmed command can start a worker."""

from dataclasses import dataclass
import json
import os
from queue import Empty, SimpleQueue
import sys
from threading import Thread
import time
import unicodedata

from . import local_control as local
from .intake import InputProblem


KEYS = {"s": "run", "p": "pause", "r": "resume", "t": "retry", "c": "cancel"}
# The job still enforces its own transitions and execution lock. Do not offer
# repeated stop requests or treat a worker with an outstanding pause as idle.
ACTIONS = {
    "ready": "spc", "running": "pc", "paused": "rc", "interrupted": "rc",
    "partial": "tc", "failed": "tc", "complete": "t", "cancel_pending": "c",
}
HINTS = {
    "ready": "Saved locally. Nothing started yet.",
    "running": "Quit leaves the worker running.",
    "pausing": "Waiting for a checkpoint.",
    "paused": "Resume checks saved progress.",
    "interrupted": "Worker stopped. Resume to continue.",
    "cancelling": "Waiting for the worker to stop.",
    "cancel_pending": "Confirm cancel to finish stopping.",
    "cancelled": "Final. Verified files kept.",
    "complete": "All files verified. Retry rechecks.",
    "failed": "Review errors before retrying.",
    "partial": "Fix errors, then retry missing files.",
    "unavailable": "Moved? Use local register DIR.",
}
RECOVERY = {
    "local_file_conflict": "Check and move the conflicting file.",
    "unsafe_local_job": "Check ownership and private access.",
    "source_checksum_mismatch": "Check source version and checksum.",
    "local_io_or_network_failure": "Check disk and network access.",
}
READ_ERRORS = (OSError, ValueError, RecursionError, OverflowError)
MIN_COLS, MIN_ROWS = 40, 12


def add_parser(commands, common):
    parser = commands.add_parser(
        "tui", parents=[common], allow_abbrev=False,
        help="monitor and control local jobs",
        description="Browse local jobs. Actions require confirmation. Quitting leaves workers running.",
    )
    parser.add_argument("--once", action="store_true", help="print a read-only snapshot and exit")


def read_rows():
    rows = list(local.overview()["jobs"])
    for i, row in enumerate(rows):
        if row.get("failed"):
            try:
                detail = local.indexed(row["job_id"]).control("status")
                if detail["job_id"] != row["job_id"]:
                    raise InputProblem("job_identity_changed")
                # Use one coherent snapshot even if a worker advanced between reads.
                files = detail.pop("files")
                row = rows[i] = dict(row, **detail)
                row["errors"] = [f for f in files if "reason" in f]
                if row["active"] is not None:
                    current = files[row["active"]]
                    row.update(active_name=current["name"], active_size=current["size"],
                               active_phase=current["phase"])
            except READ_ERRORS:
                rows[i] = dict(job_id=row["job_id"], state="unavailable")
    return rows


@dataclass(frozen=True)
class Request:
    job_id: str
    state: str
    key: str


def dispatch(request):
    """Resolve the full ID again after confirmation, never a row number or path."""
    job = local.indexed(request.job_id)
    status = job.control("status")
    if (job.id != request.job_id or status["job_id"] != request.job_id
            or status["state"] != request.state or request.key not in ACTIONS.get(request.state, "")):
        return "Job changed. Review before acting."
    action = KEYS[request.key]
    if action in ("pause", "cancel"):
        job.control(action)
        return f"{action.capitalize()} requested. Check state."
    local.background(job, action)
    return "Worker started in background."


class Board:
    """Serialize refreshes and commands. The terminal never waits on a job lock."""

    def __init__(self):
        self.rows = []
        self.cursor = self.error = 0
        self.notice = ""
        self.busy = self.writing = False
        self.results = SimpleQueue()
        self.confirm = None
        self.deadline = self.due = 0

    @property
    def selected(self):
        return self.rows[self.cursor] if self.rows else None

    def load(self, request):
        notice = ""
        if request:
            try:
                notice = dispatch(request)
            except READ_ERRORS as exc:
                notice = {
                    "job_busy": "Worker already active.",
                    "job_identity_changed": "Job changed. Check the index.",
                    "background_start_unknown": "Start uncertain. Check state first.",
                }.get(getattr(exc, "code", ""), "Action unconfirmed. Check job state.")
        try:
            rows = read_rows()
        except READ_ERRORS:
            rows, notice = [], "Cannot read local jobs. g to retry."
        self.results.put((rows, notice))

    def start(self, request=None):
        self.busy = True
        self.writing = request is not None
        Thread(target=self.load, args=(request,), daemon=True).start()

    def update(self, now):
        try:
            rows, notice = self.results.get_nowait()
        except Empty:
            pass
        else:
            previous = self.selected and self.selected["job_id"]
            self.rows = rows
            self.cursor = next((i for i, r in enumerate(rows) if r["job_id"] == previous), 0)
            if not self.selected or self.selected["job_id"] != previous:
                self.error = 0
            self.busy = self.writing = False
            self.notice = notice
            self.due = now + 2
        if self.confirm and now >= self.deadline:
            self.confirm = None
            self.notice = "Confirmation expired."
        if not self.confirm and not self.busy and now >= self.due:
            self.start()

    def input(self, key):
        if self.writing:
            return True
        if key in ("q", "Q"):
            return False
        if self.confirm:
            request, self.confirm = self.confirm, None
            if key == "y" and time.monotonic() < self.deadline:
                self.start(request)
            else:
                self.notice = "No action taken."
            return True
        if key == "\x1b":
            return False
        if key == "g":
            self.due = 0
            self.notice = ""
        if not self.rows:
            return True
        if key in ("j", "k", "KEY_UP", "KEY_DOWN", "\t"):
            step = -1 if key in ("k", "KEY_UP") else 1
            self.cursor = (self.cursor + step) % len(self.rows)
            self.error = 0
            self.notice = ""
        if key in ("[", "]"):
            self.error = (self.error + (1 if key == "]" else -1)) % max(1, self.selected.get("failed", 0))
        if key in KEYS:
            row = self.selected
            if self.busy:
                self.notice = "Refreshing. Try again shortly."
            elif key not in ACTIONS.get(row["state"], ""):
                self.notice = f"Cannot {KEYS[key]} a {row['state']} job."
            else:
                self.confirm = Request(row["job_id"], row["state"], key)
                self.deadline = time.monotonic() + 15
        return True


def _width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _clip(chars, width):
    out = []
    for char in chars:
        width -= _width(char)
        if width < 0:
            break
        out.append(char)
    return "".join(out)


def shorten(text, width):
    if width is None or sum(map(_width, text)) <= width:
        return text
    if width < 5:
        return _clip(text, width)
    tail = min(12, (width - 3) // 2)
    return _clip(text, width - tail - 3) + "..." + _clip(reversed(text), tail)[::-1]


def meter(label, count, total, size, width, unicode):
    text = f"{label}  {size(count)} / {size(total)}"
    percent = f"{100 * count // total:3}%"
    space = (width or 0) - len(text) - len(percent) - 4
    filled, empty = ("━", "─") if unicode else ("#", "-")
    done = max(0, space) * count // total
    bar = filled * done + empty * (space - done) if space > 3 else ""
    return f"{text}  {bar}  {percent}" if bar else f"{text} {percent}"


def handle(rows, index, width=12):
    # overview is sorted by full ID. Keep snapshots copyable even on collisions.
    key = rows[index]["job_id"]
    for neighbor in (index - 1, index + 1):
        if 0 <= neighbor < len(rows):
            shared = os.path.commonprefix((key, rows[neighbor]["job_id"]))
            width = max(width, len(shared) + 1)
    return "@" + key[:width]


def details(row, size, width, unicode, error=None):
    """Current bytes may be a local recheck. Labels can be user-defined."""
    if "total" not in row:
        return [], HINTS["unavailable"]
    lines = [
        ("title", shorten(("Label  " if row.get("custom_label") else "First file  ") + row["label"], width)),
        ("verified", meter("Verified", row["verified_bytes"], row["total_bytes"], size, width, unicode)),
    ]
    if row["active"] is not None:
        label = {"checking": "Checking", "downloading": "Downloading"}.get(row.get("active_phase"), "Active")
        if row["state"] not in local.ACTIVE:
            label = "Last"
        name = row.get("active_name") or "(see local status)"
        lines.append(("text", shorten(f"{label} #{row['active'] + 1}  {name}", width)))
        if row.get("active_size"):
            lines.append(("text", meter("Current ", row["current_bytes"], row["active_size"], size, width, unicode)))
        if row.get("bytes_per_second"):
            lines.append(("verified", shorten(local.rate_line(row, size), width)))
    elif row.get("interrupted_file") is not None:
        lines.append(("warn", f"Stopped at #{row['interrupted_file'] + 1}  {size(row['current_bytes'])} read"))
    hint = HINTS[row["state"]]
    failures = row.get("errors", [])
    for i, failure in enumerate(failures):
        if error is None or i == error % len(failures):
            title = f"Error {i + 1}/{len(failures)}  {failure['name']}"
            lines.extend([("error", shorten(title, width)), ("error", shorten("! " + failure["reason"], width))])
            if row["state"] in ("partial", "failed"):
                hint = RECOVERY.get(failure["reason"], hint)
    return lines, hint


def layout(board, cols, height, size, unicode=False):
    """Return styled, width-bounded lines, leaving the lower-right cell alone."""
    width = cols - 1
    if height < MIN_ROWS or cols < MIN_COLS:
        return [("warn", f"Resize to {MIN_COLS}x{MIN_ROWS}"), ("text", "q quit")]
    rows = board.rows
    active = sum(r["state"] in local.ACTIVE for r in rows)
    position = f"{board.cursor + 1 if rows else 0}/{len(rows)}"
    title = f"LOCAL JOBS   {position}"
    count = f"{active} active"
    lines = [("title", title.ljust(width - len(count)) + count)]
    if not rows:
        text = board.notice or ("Reading local jobs..." if board.busy else "No registered jobs.")
        lines.append(("text", text))
        if not board.busy and not board.notice:
            lines.extend([("dim", "Save a job in a new directory"),
                          ("title", "local submit MANIFEST -o DIR"),
                          ("title", "demo --local -o practice")])
        return lines + [("dim", "g refresh   q quit")]
    row = board.selected
    body, hint = details(row, size, width, unicode, board.error)
    if height >= 16:
        body.insert(0, ("dim", ("─" if unicode else "-") * width))
    options = "   ".join(f"{k} {KEYS[k]}" for k in ACTIONS.get(row["state"], ""))
    footer = [
        ("warn" if board.notice else "text", board.notice or hint),
        ("title", "Sending request..." if board.writing else options),
        ("dim", "" if board.writing else "j/k jobs  [ ] errors  g refresh  q quit"),
    ]
    file_width = 9 if any(r.get("total", 0) >= 1000 for r in rows) else 7
    show_pct = width >= 32 + file_width
    key_len = min(12, width - 19 - file_width - 5 * show_pct)
    title = f"  {'JOB':<{key_len + 1}} {'STATE':<14} {'FILES':>{file_width}}"
    if show_pct:
        title += " DONE"
    label_width = width - len(title) - 2
    heading = "  LABEL" if any(row.get("custom_label") for row in rows) else "  FIRST FILE"
    lines.append(("dim", title + (heading if label_width >= 10 else "")))
    capacity = min(12, height - len(body) - len(footer) - len(lines))
    start = max(0, min(board.cursor - capacity // 2, len(rows) - capacity))
    for i, item in enumerate(rows[start:start + capacity], start):
        selected = i == board.cursor
        state = item["state"]
        name = shorten(handle(rows, i, key_len), key_len + 1)
        text = f"{'> ' if selected else '  '}{name} {state:<14}"
        if "total" in item:
            pct = 100 * item["verified_bytes"] // item["total_bytes"]
            files = f"{item['completed']}/{item['total']}"
            text += f" {files:>{file_width}}"
            if show_pct:
                text += f" {pct:3}%"
            if label_width >= 10:
                text += "  " + shorten(item["label"], label_width)
        role = "error" if state == "unavailable" or item.get("failed") else "text"
        if state == "complete":
            role = "verified"
        lines.append(("selected" if selected else role, text))
    lines += body
    if board.confirm:
        request = board.confirm
        action = KEYS[request.key].upper()
        warning = {"c": "Cannot resume. Keep verified.", "p": "At the next checkpoint."}
        message = warning.get(request.key, "Background. May use network.")
        full_id = "@" + request.job_id
        # Include every digit even on narrow terminals and on prefix collisions.
        footer = [("warn", f"{action}?  {message}")]
        footer += [("title", full_id[i:i + width]) for i in range(0, len(full_id), width)]
        footer.append(("warn", "y confirm    any other key backs out"))
    return lines[:height - len(footer)] + [("text", "")] * (height - len(lines) - len(footer)) + footer


def screen(win, color, size):
    import curses
    board = Board()
    win.keypad(True)
    win.timeout(150)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    unicode = (win.encoding or "").lower().replace("-", "") == "utf8"
    styles = {"title": curses.A_BOLD, "dim": curses.A_DIM, "selected": curses.A_REVERSE}
    if color and curses.has_colors():
        try:
            curses.use_default_colors()
            for i, (role, hue) in enumerate([
                ("title", curses.COLOR_CYAN), ("verified", curses.COLOR_GREEN),
                ("warn", curses.COLOR_YELLOW), ("error", curses.COLOR_RED)
            ], 1):
                curses.init_pair(i, hue, -1)
                styles[role] = styles.get(role, 0) | curses.color_pair(i)
        except curses.error:
            pass
    while True:
        board.update(time.monotonic())
        height, cols = win.getmaxyx()
        small = cols < MIN_COLS or height < MIN_ROWS
        if small:
            board.confirm = None
        win.erase()
        for y, (role, text) in enumerate(layout(board, cols, height, size, unicode)):
            if y < height and cols > 1:
                try:
                    win.addstr(y, 0, text[:cols - 1], styles.get(role, 0))
                except curses.error:
                    pass  # A resize can invalidate this frame.
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if isinstance(key, int):
            key = curses.keyname(key).decode("ascii", errors="ignore")
        if small and key not in ("q", "Q", "\x1b"):
            continue
        if not board.input(key):
            return 0
        if board.confirm:
            # Never accept a pasted or queued 'y' as a second interaction.
            curses.flushinp()


def command(args, display, size):
    if display.json:
        print(json.dumps(local.overview()), flush=True)
        return 0
    if (args.once or not (sys.stdin.isatty() and sys.stdout.isatty())
            or os.getenv("TERM", "dumb") in ("", "dumb", "unknown")):
        rows = read_rows()
        lines = [display.title(f"Local jobs  /  {len(rows)}")]
        if not rows:
            lines.append(f"No registered jobs. Try {display.program} local submit MANIFEST -o DIR")
            lines.append(f"Practice offline  {display.program} demo --local -o practice")
        for i, row in enumerate(rows):
            files = f"   {row['completed']}/{row['total']} files" if "total" in row else ""
            lines.extend(["", f"{handle(rows, i)}  {row['state'].upper()}{files}"])
            body, hint = details(row, size, None, False)
            lines.extend(text for _, text in body)
            lines.append(hint)
            if row["state"] in ("ready", "paused", "interrupted", "partial", "failed"):
                action = KEYS[ACTIONS[row["state"]][0]]
                lines.append(f"Next  {display.program} local {action} {handle(rows, i)} -b")
        display.frame(lines)
        return 0
    try:
        import curses
    except ImportError:
        raise InputProblem("curses_unavailable") from None
    try:
        return curses.wrapper(screen, display.live, size)
    except curses.error:
        raise InputProblem("terminal_unavailable") from None
