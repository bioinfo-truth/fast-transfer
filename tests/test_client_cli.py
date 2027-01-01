"""Offline client tests. Real order service and credentials are never required."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from fast_transfer import cli, client
from test_safe_download import Response

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples/ncbi-ecoli-protein/manifest.json'


class ClientTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.token = self.root / 'token'
        self.secret = 'TEST_PRIVATE_TOKEN_' * 3
        self.token.write_text(self.secret + '\n')
        self.token.chmod(0o600)
        self.manifest = self.root / 'manifest.json'
        self.data = b'example content'
        sample = json.loads(EXAMPLE.read_text())
        self.entry = sample['files'][0]
        self.entry.update(name='a.bin', size=len(self.data), md5=hashlib.md5(self.data).hexdigest())
        self.manifest.write_text(json.dumps(sample))
        env = patch.dict(os.environ, FAST_TRANSFER_TOKEN_FILE=str(self.token),
                         FAST_TRANSFER_API='http://127.0.0.1:8765')
        env.start()
        self.addCleanup(env.stop)
        disk = patch('fast_transfer.space.shutil.disk_usage', return_value=MagicMock(free=20*1024**3))
        disk.start()
        self.addCleanup(disk.stop)

    def invoke(self, *argv, code=0, tty=False):
        out = io.StringIO()
        out.isatty = lambda: tty
        with contextlib.redirect_stdout(out):
            result = cli.main(list(map(str, argv)))
        text = out.getvalue()
        self.assertEqual(result, code, text)
        self.assertNotIn(self.secret, text)
        self.assertNotIn('https://', text)
        if not tty or '--json' in argv:
            self.assertNotIn('\033', text)
        return text

    def test_demo_is_offline_and_never_claims_delivery(self):
        with patch.object(client, 'request') as request:
            frames = [json.loads(s) for s in self.invoke('--json', 'demo').splitlines()]
        request.assert_not_called()
        self.assertTrue(all(r['demo'] and not r['delivered'] for r in frames))
        self.assertEqual(frames[-1]['completed'], 2)

    def test_terminal_and_plain_modes(self):
        with patch.dict(os.environ, {'TERM': 'xterm', 'COLUMNS': '80', 'LINES': '24'}, clear=True), \
                patch('fast_transfer.cli.time.sleep'):
            self.assertIn('\033[', self.invoke('demo', tty=True))
            self.assertNotIn('\033[', self.invoke('demo', '--no-color', tty=True))
            os.environ['NO_COLOR'] = '1'
            self.assertNotIn('\033[', self.invoke('demo', tty=True))

    def test_check_and_doctor_need_no_token(self):
        self.token.unlink()
        self.assertIn('local_ready', self.invoke('doctor', self.root, '--json'))
        with patch('ssl.create_default_context') as context, patch('ssl.get_default_verify_paths') as paths:
            context.return_value.cert_store_stats.return_value = {'x509_ca': 0}
            paths.return_value.capath = '/certs'
            self.assertIn('lazy loading', self.invoke('doctor', self.root))
            paths.return_value.capath = None
            self.assertIn('empty_ca_store', self.invoke('doctor', self.root, code=2))
        self.assertEqual(json.loads(self.invoke('check', EXAMPLE, '--json'))['total_bytes'], 902395)

    def test_invalid_manifest_stops_before_submission(self):
        sample = json.loads(self.manifest.read_text())
        sample['files'][0]['url'] += '?token=' + self.secret
        self.manifest.write_text(json.dumps(sample))
        with patch.object(client, 'request') as request:
            self.assertIn('credential_or_query', self.invoke('submit', 'A', self.manifest, code=1))
            del sample['files'][0]['md5']
            sample['files'][0]['url'] = self.entry['url']
            self.manifest.write_text(json.dumps(sample))
            self.assertIn('source_checksum_required', self.invoke('submit', 'A', self.manifest, code=2))
        request.assert_not_called()

    def test_download_preserves_existing_data_and_receipt(self):
        output = self.root / 'new'
        with patch('fast_transfer.download.open_public', return_value=(Response(self.data), MagicMock(), 0)) as get:
            record = json.loads(self.invoke('download', self.manifest, '-o', output, '--json'))
            self.assertEqual(record['files'][0], json.loads((output/'.receipts/0.json').read_text()))
            self.assertEqual(record['status'], 'source_verified')
            self.assertIn('output_exists', self.invoke('download', self.manifest, '-o', output, code=1))
            get.assert_called_once()
        self.assertEqual((output/'a.bin').read_bytes(), self.data)

    def test_failed_checksum_does_not_leave_partial_or_receipt(self):
        output = self.root / 'new'
        bad = Response(b'x' * len(self.data))
        with patch('fast_transfer.download.open_public', return_value=(bad, MagicMock(), 0)):
            self.assertIn('source_checksum_mismatch', self.invoke('download', self.manifest, '-o', output, code=1))
        self.assertFalse((output/'a.bin').exists())
        self.assertEqual(list((output/'.receipts').iterdir()), [])

    def test_budget_checked_before_creating_output(self):
        output = self.root / 'new'
        with patch('fast_transfer.download.open_public') as get:
            self.invoke('download', self.manifest, '--max-file-bytes', 1, '-o', output, code=2)
            get.assert_not_called()
        self.assertFalse(output.exists())

    def test_reject_insecure_transport_or_malformed_id_before_token_read(self):
        with patch.object(client, 'read_token') as read:
            for api in ('http://example.org', 'http://127.0.0.1@elsewhere', 'https://example.org/?token=x'):
                self.invoke('status', 'A', '--api', api, code=1)
            self.invoke('status', '../A', code=1)
            read.assert_not_called()

    def test_private_regular_token_only(self):
        self.token.chmod(0o644)
        link = self.root / 'link'
        link.symlink_to(self.token)
        with patch('http.client.HTTPConnection.request') as request:
            self.invoke('status', 'A', code=1)
            self.token.chmod(0o600)
            self.invoke('status', 'A', '--token-file', link, code=1)
            request.assert_not_called()

    def test_submit_and_conflict_without_response_leaks_or_redirects(self):
        with patch('http.client.HTTPSConnection') as https:
            conn = https.return_value
            for status, expected in ((202, 'queued'), (200, 'already_queued'), (409, 'order_conflict'),
                                     (401, 'unauthorized'), (302, 'unexpected_http_status')):
                body = {'request_id': 'A', 'created': status == 202, 'private': self.secret}
                conn.getresponse.return_value = Response(json.dumps(body).encode(), status=status)
                out = self.invoke('submit', 'A', self.manifest, '--api', 'https://example.org',
                                  '--json', code=0 if status < 300 else 1)
                result = json.loads(out)
                self.assertEqual(result.get('reason', result['status']), expected)
                method, path, payload, headers = conn.request.call_args.args
                self.assertEqual((method, path), ('PUT', '/v1/orders/A'))
                self.assertEqual(json.loads(payload)['files'], [self.entry])
                self.assertEqual(headers['Authorization'], b'Bearer ' + self.secret.encode())
            self.assertEqual(conn.request.call_count, 5)

    def order(self, phase='uploading', state='ready'):
        return {'request_id': 'A', 'state': state, 'reason': self.secret,
                'files': [{'index': 0, 'phase': phase, 'reserved_bytes': 20,
                           'confirmed_parts': {'r2_part': 2, 'baidu_part': 1}}]}

    def test_watch_prints_changed_projections_and_stops(self):
        ready, done = self.order(), self.order('done', 'transfer_complete')
        with patch('http.client.HTTPConnection') as http, patch('fast_transfer.cli.time.sleep') as sleep:
            conn = http.return_value
            conn.getresponse.side_effect = [Response(json.dumps(v).encode()) for v in (ready, ready, done)]
            out = self.invoke('status', 'A', '--watch', '--json', tty=True)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(conn.request.call_args.args[:2], ('GET', '/v1/orders/A'))
        first, last = map(json.loads, out.splitlines())
        self.assertEqual(first['files'][0]['baidu_parts'], 1)
        self.assertEqual(last['completed'], 1)
        self.assertFalse(last['delivered'])

    def test_held_ends_watch(self):
        view = client.order_view(self.order('held', 'held'))
        with patch.object(client, 'request', return_value=view) as request:
            self.assertIn('HELD', self.invoke('status', 'A', '--watch', code=2))
            request.assert_called_once()

    def test_corrupt_response_and_timeout_are_sanitized(self):
        with patch('http.client.HTTPConnection') as http:
            conn = http.return_value
            for body in ({**self.order(), 'request_id': 'B'}, self.order(self.secret), {}, self.secret * 2000):
                conn.getresponse.return_value = Response(json.dumps(body).encode())
                self.assertIn('invalid_api_response', self.invoke('status', 'A', code=1))
            conn.getresponse.return_value = Response(self.secret.encode(), status=503)
            self.assertIn('service_unavailable', self.invoke('status', 'A', code=2))
            conn.request.side_effect = TimeoutError(self.secret)
            self.assertIn('api_unreachable', self.invoke('status', 'A', code=2))

    def test_reproducible_zipapp_runs_outside_checkout(self):
        app = self.root / 'fast-transfer'
        cmd = [sys.executable, '-ISB', ROOT/'scripts/build-client.py', '--output', app]
        first = subprocess.check_output(cmd, cwd=self.root)
        self.assertEqual(first, subprocess.check_output(cmd, cwd=self.root))
        self.assertTrue(os.access(app, os.X_OK))
        with zipfile.ZipFile(app) as archive:
            self.assertEqual(set(archive.namelist()), {'__main__.py', *(
                f'fast_transfer/{name}.py' for name in
                ('__init__', 'cli', 'source_probe', 'local_demo', 'archive_job', 'local_web', 'web_assets', 'local_delivery', 'local_copy', 'local_s3', 'local_ssh', 'local_links', 'local_archive', 'local_routes', 'segments', 'ena', 'sources', 'local_catalog', 'local_mcp', 'local_board', 'local_report', 'client', 'local_jobs', 'local_control', 'dashboard', 'tui', 'intake', 'space', 'download', 'safe_http'))})
        result = subprocess.check_output([sys.executable, '-ISB', app, 'check', EXAMPLE, '--json'], cwd=self.root)
        self.assertEqual(json.loads(result)['status'], 'accepted')
