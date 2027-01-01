"""Offline tests for the order dashboard and controls."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fast_transfer import cli, client
from fast_transfer.dashboard import Demo, History, Remote, Service, source
from fast_transfer.intake import InputProblem
from fast_transfer.tui import Monitor, duration, spark


class MetricsTests(unittest.TestCase):
    def test_independent_confirmation_rates_and_file_eta(self):
        h = History()
        view = Demo().snapshot()['atlas-01']
        h.add(view, 0)
        self.assertIsNone(h.eta(view, 0))
        view['files'][3]['baidu_parts'] += 8
        h.add(view, 2)
        self.assertEqual(h.rates[-1], (0, 4))
        view['completed'] = 4
        h.add(view, 6)
        self.assertIsNone(h.eta(view, 6))
        view['completed'] = 5
        h.add(view, 10)
        self.assertEqual(h.eta(view, 11), 19)
        self.assertIsNone(h.eta(view, 23))
        view['state'] = 'paused'
        h.add(view, 12)
        self.assertFalse(h.rates)
        self.assertIsNone(h.eta(view, 12))

    def test_reset_and_long_gap_clear_history(self):
        h = History()
        view = Demo().snapshot()['atlas-01']
        h.add(view, 0)
        h.add(view, 1)
        view['files'][0]['r2_parts'] -= 1
        h.add(view, 3)
        self.assertFalse(h.rates)
        for t in range(4, 80):
            h.add(view, t)
        self.assertEqual(len(h.rates), 60)
        h.add(view, 101)
        self.assertFalse(h.rates)

    def test_display_units_and_width(self):
        self.assertEqual(spark([1, 2, 0], 2), '█▁')
        self.assertEqual(spark([], 3, False), '   ')
        self.assertEqual(duration(0), '00:00')
        self.assertEqual(duration(3601), '1h 00m')
        self.assertEqual(duration(None), '--')


class DashboardTests(unittest.TestCase):
    def invoke(self, *args, code=0):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(['tui', *args, '--json']), code)
        return json.loads(buf.getvalue())

    def test_demo_runs_offline_and_never_controls_service(self):
        with patch.object(client, 'request') as http, patch.object(Service, 'call') as service:
            report = self.invoke('--demo')
            self.assertEqual(report['source'], 'OFFLINE DEMO')
            self.assertEqual(len(report['orders']), 4)
            self.invoke('--demo', 'A', code=1)
            self.invoke('--demo', '--state', '/example', code=1)
            http.assert_not_called()
            service.assert_not_called()

    def test_remote_multi_order_read_only(self):
        views = Demo().snapshot()
        orders = list(views)[:2]
        with patch.object(client, 'request', side_effect=[views[k] for k in orders]) as get:
            result = self.invoke(*orders)
            self.assertEqual([v['request_id'] for v in result['orders']], orders)
            self.assertEqual([c.args[2] for c in get.call_args_list], orders)
        backend = Remote(cli.parser().parse_args(['tui', *orders]))
        ui = Monitor(backend, orders)
        ui.input('p')
        self.assertIsNone(ui.confirm)
        self.assertIn('Read only', ui.notice)

    def test_invalid_inputs_never_reach_api(self):
        with patch.object(client, 'request') as http:
            for args in ([], ['A', 'A'], ['A', '../bad'], ['--service', 'xtransfer']):
                self.invoke(*args, code=1)
            http.assert_not_called()

    def test_controls_require_matching_state_and_confirmation(self):
        ui = Monitor(Demo(), [])
        now = time.monotonic()
        ui.results.put(('read', None, ui.backend.snapshot()))
        ui.update(now)
        ui.input('j')
        self.assertEqual(ui.selected, 'reference-02')
        ui.input('r')
        self.assertIsNone(ui.confirm)
        with patch.object(ui, 'launch') as launch:
            ui.input('p')
            ui.input('n')
            launch.assert_not_called()
            ui.input('p')
            ui.input('y')
            launch.assert_called_once_with(control=('reference-02', 'pause'))
        ui.input('j')
        ui.input('r')
        self.assertEqual(ui.confirm, ('archive-03', 'resume'))
        with patch.object(ui, 'launch') as launch:
            ui.confirm_until = now-1
            ui.input('y')
            launch.assert_not_called()
        self.assertFalse(ui.input('q'))

    def test_refresh_defers_control_and_rechecks_state(self):
        ui = Monitor(Demo(), [])
        ui.results.put(('read', None, ui.backend.snapshot()))
        ui.update(time.monotonic())
        ui.pending.add(None)
        ui.input('p')
        self.assertIsNone(ui.confirm)
        ui.results.put(('read', None, ui.backend.snapshot()))
        ui.update(time.monotonic())
        self.assertEqual(ui.confirm, ('atlas-01', 'pause'))
        ui.input('n')
        ui.results.put(('read', None, 'service_command_failed'))
        ui.update(time.monotonic())
        ui.input('p')
        self.assertFalse(ui.confirm)
        self.assertNotIn('atlas-01', ui.history)

    def test_service_projection_rejects_unknown_state_and_untrusted_ids(self):
        service = Service(Path(sys.executable), Path.cwd())
        for order in ('bad\x1b[31m', '-x', 'bad/name'):
            with patch.object(service, 'call', return_value={'status': 'observed', 'orders': [{'request_id': order}]}):
                with self.assertRaises(InputProblem):
                    service.snapshot()
        with patch.object(service, 'call') as call:
            with self.assertRaises(InputProblem):
                service.control('A', 'run')
            call.assert_not_called()

    def test_service_uses_fixed_subcommands_and_hides_private_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp)/'trusted launcher'
            launcher.write_text("""import json, sys
assert sys.argv[1] == '--state'
if sys.argv[3] == 'status':
    print(json.dumps({'status':'observed','orders':[{'request_id':'A','state':'ready',
      'reason':'private','files':[{'index':0,'phase':'queued','reserved_bytes':0,'confirmed_parts':{}}]}]}))
else:
    print(json.dumps({'status':sys.argv[3],'request_id':sys.argv[4]}))
""")
            args = ['--service', str(launcher), '--state', tmp]
            report = self.invoke(*args)
            self.assertNotIn('private', json.dumps(report))
            self.assertEqual(report['orders'][0]['state'], 'ready')
            service = source(cli.parser().parse_args(['tui', *args]))
            for action in ('pause', 'resume'):
                service.control('A', action)
            with patch('subprocess.check_output', side_effect=subprocess.TimeoutExpired('private', 1)) as call:
                with self.assertRaisesRegex(InputProblem, 'service_command_failed'):
                    service.control('A', 'pause')
                call.assert_called_once()
