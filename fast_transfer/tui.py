"""Fullscreen queue monitor. Only the UI thread touches the terminal."""
import os
from queue import Empty, Queue
import sys
from threading import Thread
import time

from .dashboard import Demo, History, Remote, snapshot, source
from .intake import InputProblem


def spark(values, width, unicode=True):
    chars = '▁▂▃▄▅▆▇█' if unicode else '.:-=+*#@'
    values = list(values)[-width:]
    high = max(values, default=0) or 1
    return ''.join(chars[round(n/high*7)] for n in values).rjust(width)


def duration(seconds):
    if seconds is None:
        return '--'
    h, rem = divmod(seconds, 3600)
    return f'{h:d}h {rem//60:02}m' if h else f'{rem//60:02}:{rem%60:02}'


class Monitor:
    def __init__(self, backend, orders):
        self.backend = backend
        self.orders = list(orders)
        self.filters = list(orders)
        self.views = {}
        self.history = backend.warmup(time.monotonic()) if isinstance(backend, Demo) else {}
        self.errors = {}
        self.selected = orders[0] if orders else None
        self.confirm = None
        self.confirm_until = 0
        self.deferred = None
        self.notice = ''
        self.pending = set()
        self.due = {}
        self.results = Queue()
        self.writing = False
        self.file_start = None

    def refresh(self, key, control):
        # A slow network request must not trap keyboard input or block other orders.
        try:
            if control:
                self.backend.control(*control)
                self.results.put(('control', control, None))
            elif key is None:
                self.results.put(('read', key, self.backend.snapshot()))
            else:
                self.results.put(('read', key, {key: self.backend.get(key)}))
        except InputProblem as exc:
            self.results.put(('control' if control else 'read', key, exc.code))
        except Exception:
            self.results.put(('control' if control else 'read', key, 'refresh_failed'))

    def launch(self, key=None, control=None):
        self.pending.add(key)
        self.writing = bool(control)
        Thread(target=self.refresh, args=(key, control), daemon=True).start()

    def update(self, now):
        while True:
            try:
                kind, key, data = self.results.get_nowait()
            except Empty:
                break
            if kind == 'control':
                self.pending.discard(None)
                self.writing = False
                self.notice = ('Control unconfirmed. Check status before retrying.' if data
                               else f'{key[1].capitalize()} requested. Check the order state.')
                self.due.clear()
                continue
            self.pending.discard(key)
            self.due[key] = now + (self.backend.interval if isinstance(self.backend, Demo) else 3)
            if isinstance(data, str):
                self.errors[key] = data
                if key is None:
                    self.history.clear()
                else:
                    self.history.pop(key, None)
                continue
            self.errors.pop(key, None)
            if key is None:
                self.orders = self.filters or list(data)
                if self.selected not in self.orders:
                    self.selected = self.orders[0] if self.orders else None
                self.views.clear()
                for old in list(self.history):
                    if old not in data:
                        del self.history[old]
            for order in ([key] if key else self.orders):
                if order not in data:
                    self.errors[order] = 'order_missing'
                    continue
                self.errors.pop(order, None)
                self.views[order] = data[order]
                self.history.setdefault(order, History()).add(data[order], now)
        if self.deferred and not self.pending:
            order, key = self.deferred
            self.deferred = None
            if self.selected == order:
                self.input(key)
        if self.confirm and now >= self.confirm_until:
            self.confirm = None
            self.notice = 'Confirmation expired'
        if self.confirm or self.writing:
            return
        targets = self.orders if isinstance(self.backend, Remote) else [None]
        for key in sorted(targets, key=lambda k: self.due.get(k, 0)):
            if len(self.pending) >= 4:
                break
            if key not in self.pending and self.due.get(key, 0) <= now:
                self.launch(key)

    def input(self, key):
        if self.writing:
            return True
        self.deferred = None
        if self.confirm:
            order, action = self.confirm
            self.confirm = None
            if key == 'y' and time.monotonic() < self.confirm_until:
                self.notice = 'Waiting for the service...'
                self.launch(control=(order, action))
            else:
                self.notice = 'Cancelled'
            return True
        if key in ('q', 'Q', '\x1b'):
            return False
        if key in ('j', 'k', 'KEY_DOWN', 'KEY_UP', '\t') and self.orders:
            delta = -1 if key in ('k', 'KEY_UP') else 1
            self.selected = self.orders[(self.orders.index(self.selected)+delta) % len(self.orders)]
            self.file_start = None
            self.notice = ''
        if key in ('[', ']') and self.selected in self.views:
            files = self.views[self.selected]['files']
            first = next((i for i, f in enumerate(files) if f['phase'] != 'done'), len(files))
            start = first if self.file_start is None else self.file_start
            self.file_start = max(0, min(len(files)-1, start + (1 if key == ']' else -1)))
        if key == 'g':
            self.due.clear()
            self.file_start = None
            self.notice = ''
        if key in ('p', 'r'):
            view = self.views.get(self.selected)
            expected = 'ready' if key == 'p' else 'paused'
            if not self.backend.writable:
                self.notice = 'Read only. Use the service host for controls.'
            elif self.pending and self.selected:
                self.deferred = self.selected, key
                self.notice = 'Checking current state...'
            elif self.errors.get(None) or not view:
                self.notice = 'Wait for a successful refresh.'
            elif view['state'] != expected:
                self.notice = f'Only {expected} orders support this action.'
            else:
                self.confirm = self.selected, 'pause' if key == 'p' else 'resume'
                self.confirm_until = time.monotonic() + 15
        return True


def screen(win, monitor, color, size):
    import curses
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    win.timeout(120)
    win.keypad(True)
    unicode = (win.encoding or '').lower().replace('-', '') == 'utf8'
    shades = [0] * 5
    if color and curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            for i, fg in enumerate((curses.COLOR_CYAN, curses.COLOR_GREEN,
                                    curses.COLOR_YELLOW, curses.COLOR_RED), 1):
                curses.init_pair(i, fg, -1)
                shades[i] = curses.color_pair(i)
        except curses.error:
            pass

    def put(y, x, message, shade=0, attr=0):
        if 0 <= y < height and x < width:
            try:
                win.addstr(y, x, message[:width-x], shades[shade] | attr)
            except curses.error:
                pass  # Terminal resized between getmaxyx and drawing.

    bold, dim = curses.A_BOLD, curses.A_DIM
    full, empty = ('━', '─') if unicode else ('#', '-')
    while True:
        now = time.monotonic()
        monitor.update(now)
        height, width = win.getmaxyx()
        width -= 1
        win.erase()
        small = height < 19 or width < 63
        if small:
            put(0, 0, 'fast-transfer / resize to 64 x 19', 3)
            put(1, 0, 'q quit')
            monitor.confirm = None
        else:
            orders = monitor.orders
            current = monitor.selected
            label = monitor.backend.label
            put(0, 1, '❯❯ FAST TRANSFER' if unicode else '>> FAST TRANSFER', 1, bold)
            put(0, 21, label, 3 if isinstance(monitor.backend, Demo) else 2, bold)
            put(0, width-11, time.strftime('%H:%M:%S'), 0, dim)
            capacity = max(2, min(12, height-17))
            index = orders.index(current) if current else 0
            offset = max(0, min(index-capacity//2, len(orders)-capacity))
            column = min(34, width-42)
            put(2, 2, f'ORDERS  {index+1 if orders else 0}/{len(orders)}', 1, bold)
            put(2, column, 'STATE              FILES    PROGRESS', 0, dim)
            if not orders:
                put(3, 3, 'Loading...' if monitor.pending else 'No orders')
            for i, order in enumerate(orders[offset:offset+capacity]):
                y = 3+i
                selected = order == current
                view = monitor.views.get(order)
                issue = monitor.errors.get(order) or monitor.errors.get(None)
                short = order if len(order) <= column-5 else order[:column-14] + '...' + order[-6:]
                put(y, 1, ('> ' if selected else '  ') + short, 1 if selected else 0,
                    bold | curses.A_REVERSE if selected else 0)
                state = 'STALE' if issue else view['state'] if view else 'loading'
                put(y, column, state, 4 if issue or state == 'held' else 3 if state == 'paused' else 2)
                if view:
                    total, done = len(view['files']), view['completed']
                    put(y, column+19, f'{done:2}/{total:<2}')
                    bar = width-column-29
                    filled = done*bar//max(1, total)
                    put(y, column+28, full*filled, 2)
                    put(y, column+28+filled, empty*(bar-filled), 0, dim)
            y = 4+min(capacity, max(1, len(orders)))
            view = monitor.views.get(current)
            hist = monitor.history.get(current)
            issue = monitor.errors.get(None) or monitor.errors.get(current)
            if issue:
                put(y, 2, f'{issue}  /  retrying', 4, bold)
            elif view and hist:
                eta = duration(hist.eta(view, now))
                put(y, 2, current[:width-25], 1, bold)
                put(y, width-22, f'ETA ~ {eta}' if eta != '--' else 'ETA  --', 3)
                for n, name in enumerate(('R2', 'BAIDU')):
                    values = [pair[n] for pair in hist.rates]
                    rate = f'{values[-1]:6.2f}' if values else '    --'
                    put(y+2+n, 2, f'{name:<6} {rate} parts/s', n+1)
                    put(y+2+n, 26, spark(values, min(60, width-28), unicode), n+1)
                reserved = sum(r['reserved_bytes'] for r in view['files'])
                put(y+4, 2, f'Confirmed parts  /  {size(reserved)} reserved  /  ETA by files', 0, dim)
                put(y+6, 2, 'FILE    PHASE           R2 PARTS   BAIDU PARTS    NAS', 1, bold)
                files = view['files']
                first = next((i for i, row in enumerate(files) if row['phase'] != 'done'), len(files))
                space = height-y-10
                start = max(0, min(first if monitor.file_start is None else monitor.file_start,
                                   len(files)-space))
                for i, row in enumerate(files[start:start+space]):
                    nas = 'OK' if row['nas_verified'] else '--'
                    put(y+7+i, 2, f"#{row['index']+1:02}     {row['phase']:<13}   {row['r2_parts']:>8}   "
                        f"{row['baidu_parts']:>11}    {nas}")
            if monitor.confirm:
                order, action = monitor.confirm
                prompt = f'{action.upper()} {order}?  y confirm / other cancel'
                if len(prompt) > width-3:
                    monitor.confirm = None
                    monitor.notice = 'Widen the terminal to confirm the full order ID.'
                else:
                    put(height-2, 1, prompt, 3, bold)
            if not monitor.confirm:
                put(height-3, 1, monitor.notice, 3)
                keys = 'j/k order  [ ] files  g refresh  q quit'
                if monitor.backend.writable:
                    keys += '  p pause  r resume'
                put(height-2, 1, keys, 1, bold)
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if isinstance(key, int):
            key = curses.keyname(key).decode('ascii', errors='ignore')
        if not monitor.input(key):
            return 0


def run(args, display, size):
    backend = source(args)
    if args.once or display.json or not (sys.stdin.isatty() and sys.stdout.isatty()) or os.getenv('TERM') == 'dumb':
        views = snapshot(backend, args.orders)
        if display.json:
            import json
            print(json.dumps({'source': backend.label, 'orders': views}))
        else:
            for view in views:
                display.order(view, demo=args.demo)
                display.lines = 0
            if not views:
                print('No orders')
        return 0
    try:
        import curses
    except ImportError:
        raise InputProblem('curses_unavailable') from None
    try:
        return curses.wrapper(screen, Monitor(backend, args.orders), display.live, size)
    except curses.error:
        raise InputProblem('terminal_unavailable') from None
