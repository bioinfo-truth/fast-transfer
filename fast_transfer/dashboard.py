"""Dashboard sources and metrics. Keep queue mutations in the installed service."""
from collections import deque
import json
import subprocess
import sys

from . import client
from .intake import InputProblem


class History:
    """Measure confirmed parts separately. Estimate time only from full file intervals."""
    def __init__(self):
        self.rates = deque(maxlen=60)
        self.finishes = deque(maxlen=8)
        self.previous = None

    def add(self, view, now):
        parts = tuple(sum(f[key] for f in view['files']) for key in ('r2_parts', 'baidu_parts'))
        done = view['completed']
        ready = view['state'] == 'ready'
        if self.previous:
            then, counts, completed, running = self.previous
            elapsed = now - then
            if (not 0 < elapsed <= 20 or not running or not ready or done < completed
                    or any(a < b for a, b in zip(parts, counts))):
                self.rates.clear()
                self.finishes.clear()
            else:
                self.rates.append(tuple((a-b)/elapsed for a, b in zip(parts, counts)))
                if done > completed:
                    self.finishes.append((now, done))
        self.previous = now, parts, done, ready

    def eta(self, view, now):
        if len(self.finishes) < 2 or view['state'] != 'ready':
            return None
        start, first = self.finishes[0]
        end, last = self.finishes[-1]
        interval = (end-start)/(last-first)
        remaining = (len(view['files'])-last)*interval - (now-end)
        return round(remaining) if remaining >= 1 and now-end < 3*interval else None


class Service:
    """Use only status/pause/resume from a trusted local xtransfer release."""
    label = 'LOCAL SERVICE'
    writable = True

    def __init__(self, executable, state):
        if not executable.is_file() or not state.is_dir():
            raise InputProblem('service_path_invalid')
        self.command = [sys.executable, '-IB', str(executable.resolve()), '--state', str(state.absolute())]

    def call(self, *args):
        try:
            raw = subprocess.check_output([*self.command, *args], timeout=10,
                                          stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            raise InputProblem('service_command_failed', 'manual_review') from None

    def snapshot(self):
        data = self.call('status')
        rows = data.get('orders')
        if data.get('status') != 'observed' or not isinstance(rows, list):
            raise InputProblem('invalid_service_response')
        orders = {}
        for row in rows:
            if not isinstance(row, dict) or not client.valid_id(row.get('request_id')) or row['request_id'] in orders:
                raise InputProblem('invalid_service_response')
            orders[row['request_id']] = client.order_view(row)
        return orders

    def control(self, order, action):
        if not client.valid_id(order) or action not in ('pause', 'resume'):
            raise InputProblem('invalid_control')
        result = self.call(action, order)
        if result.get('status') != action or result.get('request_id') != order:
            raise InputProblem('unconfirmed_control', 'manual_review')


class Remote:
    label = 'API / READ ONLY'
    writable = False

    def __init__(self, args):
        self.api = args.api
        self.token_file = args.token_file

    def get(self, order):
        return client.request(self.api, self.token_file, order)


class Demo:
    label = 'OFFLINE DEMO'
    writable = True
    interval = 0.65

    def __init__(self):
        self.steps = {'atlas-01': 43, 'reference-02': 28, 'archive-03': 0, 'pilot-04': 120}
        self.paused = {'archive-03'}

    def control(self, order, action):
        if action == 'pause':
            self.paused.add(order)
        else:
            self.paused.remove(order)

    def warmup(self, now):
        """Simulate the preceding samples so the demo opens with visible trends."""
        history = {order: History() for order in self.steps}
        for order in self.steps:
            if order not in self.paused and self.steps[order] < 120:
                self.steps[order] = max(0, self.steps[order]-26)
        for tick in range(26, 0, -1):
            for order, view in self.snapshot().items():
                history[order].add(view, now-tick*self.interval)
        return history

    def snapshot(self):
        orders = {}
        for order, step in self.steps.items():
            state = 'transfer_complete' if step == 120 else 'paused' if order in self.paused else 'ready'
            files = []
            for index in range(10):
                t = step - 12*index
                phase = ('done' if t >= 12 else 'verified' if t == 11 else 'uploading' if t >= 5
                         else 'staging' if t >= 0 else 'queued')
                files.append({'index': index, 'phase': phase,
                              'reserved_bytes': 0 if phase in ('queued', 'done') else 1024**3,
                              'confirmed_parts': {'r2_part': (0, 4, 12, 16, 24, 32)[max(0, min(t, 5))],
                                                  'baidu_part': (0, 8, 12, 20, 24, 28, 32)[max(0, min(t-5, 6))]}})
            orders[order] = client.order_view({'request_id': order, 'state': state, 'files': files})
            if state == 'ready':
                self.steps[order] += 1
        return orders


def source(args):
    if len(args.orders) > 64 or len(set(args.orders)) != len(args.orders) or not all(map(client.valid_id, args.orders)):
        raise InputProblem('invalid_order_id')
    if args.demo:
        if args.service or args.state or args.orders:
            raise InputProblem('demo_is_offline')
        return Demo()
    if args.service or args.state:
        if not args.service or not args.state:
            raise InputProblem('service_and_state_required')
        return Service(args.service, args.state)
    if not args.orders:
        raise InputProblem('orders_or_demo_required')
    return Remote(args)


def snapshot(source, orders):
    """One-shot output for scripts and terminals without curses."""
    if isinstance(source, Remote):
        return [source.get(order) for order in orders]
    views = source.snapshot()
    if not orders:
        return list(views.values())
    if any(order not in views for order in orders):
        raise InputProblem('order_missing')
    return [views[order] for order in orders]
