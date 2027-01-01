"""Portable fast-transfer terminal client."""
import argparse
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import ssl
import sys
import time

from . import client, local_control, local_jobs
from .download import download_batch
from .intake import InputProblem, assess, load_manifest
from .space import BackendNeeds, DiskProbe, preflight_workspace

VERSION = '0.5.0-dev'
HINTS = {
    'head_not_supported': 'Supply --size and --sha256 from a trusted record, without --probe.',
    'head_probe_failed': 'No usable HEAD response. Check connectivity or supply size and checksum offline.',
    'ambiguous_head_metadata': 'Inspect the source headers before using a public link.',
    'head_metadata_conflict': 'Size or digest differs. Check the exact source version before retrying.',
    'invalid_head_checksum': 'No reliable SHA-256 header. Provide verified metadata without --probe.',
    'sra_foreground_required': 'For archive-only fallback, use foreground get without -b or --submit-only.',
    'invalid_sra_candidate': 'Review the archive record, public status, expected length and checksums.',
    'library_layout_unknown': 'Review the library layout in the source metadata.',
    'sra_toolkit_required': 'A compatible local SRA Toolkit is required for archive conversion.',
    'invalid_job_label': 'Use label DIR NAME to set or repair a label of 1..48 letters, numbers, spaces, dots, plus signs, underscores or hyphens.',
    'delivery_record_changed': 'The receipt changed. Check local deliveries @ID --json before a new attempt.',
    'delivery_review_mismatch': 'Check the full delivery ID in local deliveries @ID --json.',
    'operator_review_not_allowed': 'Check the original order with status ORDER_ID.',
    'delivery_review_required': 'Review the previous result and destination before an explicit retry.',
    'web_port_busy': 'Choose an unused local port or pass --port 0.',
    'web_loopback_unavailable': 'The local Web listener could not start. Try board --once in this environment.',
    'web_session_file_required': 'Supply --session-file NEW_FILE to keep the private access link out of logs.',
    'invalid_job_scope': 'Limit actions with --job FULL_ID. See local list --json.',
    'invalid_web_port': 'Select an available port from 1 to 65535, or 0 for automatic.',
    'absolute_directory_required': 'Create a private (0700) directory. Supply its absolute path.',
    'unsafe_delivery_directory': 'Choose an existing owner-only directory (0700) without symlinks.',
    'delivery_path_unavailable': 'Check that the full path and mount exist and are accessible.',
    'ssh_invalid_host': 'Use a trusted SSH configuration alias, e.g. lab-transfer.',
    'ssh_invalid_directory': 'Choose a home-relative directory, e.g. project/batch.',
    'delivery_confirmation_required': 'Review the target first, then confirm --apply --yes.',
    'apply_required': 'Use --apply to request a real transfer. Review costs first.',
    'verified_job_required': 'Only a complete local job can be delivered. Check local status.',
    'delivery_directory_conflict': 'Select a separate private destination outside the source job.',
    'delivery_source_changed': 'Run local verify DIR before attempting another delivery.',
    'redistribution_review_required': 'Operator orders require a reviewed v1 manifest.',
    'operator_configuration_required': 'Configure the authorized operator API and a private token file.',
    'operator_submission_unknown': 'Check the original order before submitting again.',
    's3_sdk_unavailable': 'Use the Python client with an approved boto3 installation.',
    's3_write_unknown': 'Check the remote object and its checksum before retrying.',
    'ssh_publish_unknown': 'Verify the remote directory before retrying.',
    'invalid_route_config': 'Check --connections, --chunk-bytes, --route and --retries.',
    'mirror_mapping_required': 'Use --mirrors FILE for a batch of multiple files.',
    'plan_requires_review': 'Inspect plan INPUT --json and resolve the missing items first.',
    'download_confirmation_required': 'Review total bytes and free space. Use --yes to confirm.',
    'invalid_transfer_policy': 'Check the JSON keys and integer values in --config.',
    'output_directory_required': 'Choose a new directory with -o DIR.',
    'catalog_version_required': 'Use catalog show NAME, then select NAME@VERSION.',
    'catalog_version_exists': 'Use catalog show NAME@VERSION to review the existing entry.',
    'catalog_not_found': 'Try catalog list, or catalog add NAME@VERSION MANIFEST.',
    'catalog_version_conflict': 'Existing version differs. Use a new version.',
    'invalid_accession': 'Check the public run or project ID.',
    'ena_timeout': 'Retry metadata lookup later. File availability is unknown.',
    'ena_access_denied': 'Only public ENA records are supported.',
    'ena_unavailable': 'Try later, or use --ena-report FILE with a saved ENA file report.',
    'invalid_source_options': 'Use plan --help or get --help to check source-specific options.',
    'invalid_arguments': 'Check COMMAND --help for required arguments and options.',
    'invalid_watch_interval': 'Set --interval to 1..86400 seconds.',
    'unknown_job_id': 'Check local list or use the original job directory.',
    'invalid_job_id': 'Use @ followed by at least eight hexadecimal ID characters.',
    'ambiguous_job_id': 'Use a longer ID from local list --json.',
    'job_directory_missing': 'Use the job directory containing .ft or @ID from local list.',
    'unsafe_local_job': 'Use a private, owner-only directory (0700) and regular files (0600).',
    'invalid_job_transition': 'Check local status first. Use run for ready, resume for paused, retry for failed or partial.',
    'job_busy': 'A worker is active. Use local status DIR --watch.',
    'too_many_local_files': 'Split the manifest into batches of at most 5000 files.',
    'report_output_conflict': 'Choose a new report outside job metadata and data files.',
    'report_output_exists': 'Choose a new report name.',
    'report_write_failed': 'Check free space and write access for the report.',
    'report_format_conflict': 'Use --format tsv -o FILE with --json.',
    'confirmation_required': 'Read local status first. Use --yes to confirm cancellation.',
    'invalid_download_budget': 'Set a positive --max-file-bytes and --timeout in seconds.',
    'orders_or_demo_required': 'Try fast-transfer tui --demo or provide order IDs.',
    'service_and_state_required': 'Provide both --service /path/to/xtransfer and --state DIR.',
    'terminal_unavailable': 'Try --once for a snapshot.',
    'curses_unavailable': 'Use a Python build with curses, or try --once.',
    'token_file_required': 'Set FAST_TRANSFER_TOKEN_FILE or use --token-file.',
    'invalid_token_file': 'Use a private, owner-only API token file (0600).',
    'invalid_api_origin': 'Use an HTTPS origin without a path or credentials.',
    'api_https_required': 'Use HTTPS or a local tunnel to 127.0.0.1.',
    'order_conflict': 'This ID is bound to different input. Check the original order.',
    'api_unreachable': 'Check API availability and TLS. Check status before resubmitting.',
    'unauthorized': 'Check your API token file.',
    'order_missing': 'Check the order ID and API origin.',
    'service_unavailable': 'Check order status before retrying with the same ID.',
    'invalid_api_response': 'Check the API version and order status before retrying.',
    'output_exists': 'Choose a new output directory.',
    'file_budget_exceeded': 'Review file sizes and --max-file-bytes.',
    'disk_budget_exceeded': 'Check free space for the whole batch and reserve.',
    'space_path_unavailable': 'Choose an existing, accessible parent directory and a new child directory.',
    'space_workspace_reserve': 'Check free space on the destination and system volumes.',
    'source_checksum_mismatch': 'Check the source version and manifest digest.',
    'empty_ca_store': 'Check the system CA bundle before using HTTPS.',
}


def size(n):
    if n < 1024:
        return f'{n} B'
    for power, unit in enumerate(('KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'), 1):
        if n < 1024**(power+1):
            return f'{n / 1024**power:.1f} {unit}'
    return '>= 1 ZiB'


def invocation():
    executable = sys.argv[0]
    if not executable or not executable.isprintable() or executable.startswith('-'):
        return 'fast-transfer'
    return shlex.quote(executable)


class Display:
    def __init__(self, args):
        self.program = invocation()
        self.json = getattr(args, 'json', False)
        columns, rows = shutil.get_terminal_size()
        self.live = (not self.json and sys.stdout.isatty() and columns >= 56 and rows >= 14
                     and os.getenv('TERM') != 'dumb'
                     and not getattr(args, 'no_color', False) and 'NO_COLOR' not in os.environ)
        self.lines = 0
        self.width = max(20, min(84, columns - 1))
        self.unicode = (sys.stdout.encoding or '').lower().replace('-', '') == 'utf8'

    def paint(self, text, code='1;36'):
        return f'\033[{code}m{text}\033[0m' if self.live else text

    def bar(self, n, total, width):
        filled = int(width * n // max(total, 1))
        full, empty = ('━', '─') if self.live and self.unicode else ('#', '-')
        return self.paint(full * filled, '1;32') + self.paint(empty * (width - filled), '90')

    def title(self, label):
        logo = '❯❯' if self.live and self.unicode else '>>'
        return self.paint(logo + ' fast-transfer') + '  /  ' + self.paint(label, '1;37')

    def frame(self, lines):
        if self.live and self.lines:
            sys.stdout.write(f'\033[{self.lines}F\033[J')
        print('\n'.join(lines), flush=True)
        self.lines = len(lines)

    def order(self, view, *, demo=False):
        if self.json:
            print(json.dumps(view), flush=True)
            return
        files = view['files']
        done, total = view['completed'], len(files)
        label = ('OFFLINE DEMO  /  ' if demo else '') + view['request_id']
        if self.live and len(label) > self.width - 24:
            label = label[:self.width-35] + '...' + label[-8:]
        state = view['state']
        accent = '1;33' if state in ('paused', 'held') else '1;32'
        lines = [self.title(label), '',
                 '   ' + self.paint(state.upper(), accent) + f'    {done} / {total} files complete',
                 '   ' + self.bar(done, total, self.width-6)]
        active = [r for r in files if r['phase'] not in ('done', 'queued')]
        if active:
            lines.extend(['', self.paint('   FILE   STAGE         R2 PARTS   BAIDU PARTS', '90')])
        for row in active[:4]:
            phase = self.paint(f"{row['phase']:<11}", '33' if row['phase'] == 'held' else '36')
            lines.append(f"   #{row['index']+1:02}    {phase}  {row['r2_parts']:>8}   {row['baidu_parts']:>11}")
        if active:
            reserved = sum(row['reserved_bytes'] for row in files)
            lines.append(self.paint(f'   Confirmed parts  /  {size(reserved)} reserved', '90'))
        lines.append('')
        if view['nas_delivered']:
            lines.append('   NAS verified')
        if not view['delivered']:
            lines.append('   Recipient confirmation pending')
        self.frame(lines)

    def progress(self, index, entry):
        if not self.live:
            return None
        start = time.monotonic()
        last = 0

        def update(n):
            nonlocal last
            now = time.monotonic()
            if now - last < 0.15 and n != entry['size']:
                return
            last = now
            rate = int(n / max(now - start, 0.001))
            info = f"  {100*n//entry['size']:3}%  {size(n)}  {size(rate)}/s"
            bar = self.bar(n, entry['size'], max(3, self.width-len(info)-4))
            self.frame([f'   {bar}{info}'])

        print(f"   #{index+1:02}  {entry['name']}  /  {size(entry['size'])}")
        update(0)
        return update

    def result(self, data):
        if self.json:
            print(json.dumps(data), flush=True)
            return
        state = data['status']
        print(self.title(status_label(state)), flush=True)
        if state == 'local_ready':
            trust = f"{data['ca_count']} loaded CAs" if data['ca_count'] else 'CA directory (lazy loading)'
            print(f"   Python {data['python']}  /  {trust}")
            print(f"   {size(data['free_bytes'])} free  /  workspace reserve OK")
            print(f"   Next  {self.program} check MANIFEST")
        if 'reason' in data:
            reason = data['reason']
            print('   ' + self.paint(reason, '1;31'), HINTS.get(reason, ''))
        if 'request_id' in data:
            print(f"   {self.program} status {data['request_id']} --watch")
        if 'total_bytes' in data:
            count = len(data['files'])
            print(f"   {count} file{'s' if count != 1 else ''}  /  {size(data['total_bytes'])}")
        if data.get('choices'):
            print('   Available  ' + ', '.join(data['choices'][:20]))
        for issue in data.get('issues', [])[:10]:
            print('   ! ' + (issue.get('run_accession') or '') + '  ' + issue['reason'])
        for reason in data.get('reasons', []):
            print('   ' + reason)
        for row in data.get('files', []):
            reasons = ', '.join(r['code'] for r in row.get('reasons', []))
            mark = self.paint('!', '1;33') if reasons else self.paint('+', '32')
            name = row.get('name') or row.get('file') or f"#{row['index']+1}"
            print(f"   {mark}  {name}  {reasons}".rstrip())


def status_label(state):
    return {'local_ready': 'Local checks passed', 'accepted': 'Manifest accepted',
            'source_verified': 'Download verified',
            'queued': 'Order queued', 'already_queued': 'Already queued'}.get(state, state.upper())


def demo(display):
    # Exercise the same projection and rendering as status without contacting an API.
    frames = [('staging', 'queued'), ('uploading', 'staging'), ('verified', 'staged'),
              ('done', 'uploading'), ('done', 'verified'), ('done', 'done')]
    for i, phases in enumerate(frames):
        if i and display.live:
            time.sleep(0.48)
        rows = []
        for j, phase in enumerate(phases):
            parts = (32, 16)[j]
            rows.append({'index': j, 'phase': phase,
                         'reserved_bytes': 0 if phase in ('queued', 'done') else parts * 32 * 1024**2,
                         'confirmed_parts': {'r2_part': 0 if phase == 'queued' else
                                             parts // 2 if phase == 'staging' else parts,
                                             'baidu_part': parts if phase in ('verified', 'done')
                                             else parts // 2 if phase == 'uploading' else 0}})
        view = client.order_view({'request_id': 'demo', 'files': rows,
                                  'state': 'transfer_complete' if phases == ('done', 'done') else 'ready'})
        display.order({**view, 'demo': True}, demo=True)


SHORTCUTS = {
    'jobs': 'list', 'board': 'tui',
    **{name: name for name in ('run', 'pause', 'resume', 'retry', 'cancel', 'verify',
                               'report', 'label', 'deliveries', 'register')},
}


def expand_shortcuts(argv):
    """Only rewrite the top-level verb, never an argument or a private order ID."""
    argv = list(argv)
    for index, verb in enumerate(argv):
        if verb in ('--json', '--no-color', '--version'):
            continue
        args = argv[index+1:]
        action = SHORTCUTS.get(verb)
        if verb == 'status':
            if any(a.startswith('@') for a in args) and not any(
                a.split('=', 1)[0] in ('--api', '--token-file') for a in args
            ):
                action = 'status'
        if action:
            return [*argv[:index], 'local', action, *args]
        break
    return argv


class ClientParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('allow_abbrev', False)
        if sys.version_info >= (3, 14):
            kwargs.setdefault('color', False)
        super().__init__(*args, **kwargs)

    def parse_args(self, args=None, namespace=None):
        # Compose and the standalone client must authorize the same command.
        return super().parse_args(expand_shortcuts(sys.argv[1:] if args is None else args), namespace)

    def error(self, message):
        # argparse messages can include raw token files, URLs and user input.
        raise InputProblem('invalid_arguments')


def parser():
    common = ClientParser(add_help=False)
    common.add_argument('--json', action='store_true', default=argparse.SUPPRESS,
                        help='emit machine-readable JSON (one object per update)')
    common.add_argument('--no-color', action='store_true', default=argparse.SUPPRESS,
                        help='disable ANSI and animated output')
    p = ClientParser(prog=invocation().replace('%', '%%'), parents=[common],
                                description='Public data transfers  /  local HTTPS and private orders',
                                epilog='Try %(prog)s demo --local. Shortcuts for local jobs include jobs, '
                                       'board, status @ID, run, pause, resume, retry, cancel, verify, '
                                       'report, label, deliveries and register. See %(prog)s local --help.')
    p.add_argument('--version', action='store_true', help='show the client version and exit')
    sub = p.add_subparsers(dest='command')
    from . import local_catalog, local_delivery, sources
    from . import local_web
    local_web.add_parser(sub, common)
    local_delivery.add_parser(sub, common)
    sources.add_parser(sub, common)
    local_catalog.add_parser(sub, common)
    local_control.add_parser(sub, common)
    from . import local_mcp
    local_mcp.add_parser(sub, common)
    practice = sub.add_parser('demo', parents=[common], help='try a local job or a simulated order offline')
    practice.add_argument('--local', action='store_true', help='run and verify two small text files offline')
    practice.add_argument('-o', '--output', type=Path, metavar='DIR', help='keep the local practice job in a new directory')
    doctor = sub.add_parser('doctor', parents=[common], help='check local download prerequisites offline')
    doctor.add_argument('directory', type=Path, nargs='?', default=Path.cwd(),
                        help='existing parent of a future download directory')
    for name, message in [('tui', 'fullscreen order dashboard (try --demo)'),
                          ('check', 'review a manifest offline'), ('download', 'download and verify locally'),
                          ('submit', 'submit an order to the private API'), ('status', 'watch a local @ID or private ORDER_ID')]:
        cmd = sub.add_parser(name, parents=[common], help=message, allow_abbrev=False)
        if name in ('submit', 'status', 'tui'):
            if name == 'tui':
                cmd.add_argument('orders', nargs='*', metavar='ORDER_ID')
                cmd.add_argument('--demo', action='store_true', help='simulate multiple orders offline')
                cmd.add_argument('--once', action='store_true', help='print one snapshot and exit')
                cmd.add_argument('--service', type=Path, help='trusted local xtransfer script for queue controls')
                cmd.add_argument('--state', type=Path, help='existing private service state directory')
            else:
                cmd.add_argument('order', metavar='ORDER_ID')
            cmd.add_argument('--api', default=os.getenv('FAST_TRANSFER_API', 'http://127.0.0.1:8765'),
                             help='API origin (FAST_TRANSFER_API)')
            cmd.add_argument('--token-file', default=os.getenv('FAST_TRANSFER_TOKEN_FILE'),
                             help='private token file (FAST_TRANSFER_TOKEN_FILE)')
        if name not in ('status', 'tui'):
            cmd.add_argument('manifest', type=Path, metavar='MANIFEST')
        if name == 'status':
            cmd.description = 'Use status @ID [--watch] for local jobs or status ORDER_ID for the private service.'
            cmd.epilog = 'Local directories and polling options: local status --help'
            cmd.add_argument('--watch', action='store_true', help='refresh every 3s until stopped or complete')
        if name == 'download':
            cmd.add_argument('-o', '--output-dir', type=Path, required=True, help='new directory')
            cmd.add_argument('--max-file-bytes', type=int, default=1024**3, help='default 1 GiB')
            cmd.add_argument('--timeout', type=int, default=1800, help='seconds per file (default 1800)')
    return p


def run(args, display):
    if args.command in ('get', 'plan'):
        from . import sources
        return sources.command(args, display, size)
    if args.command == 'web':
        from . import local_web
        return local_web.command(args, display)
    if args.command == 'deliver':
        from . import local_delivery
        return local_delivery.command(args, display, size)
    if args.command == 'catalog':
        from . import local_catalog
        return local_catalog.command(args, display, size)
    if args.command == 'mcp':
        from . import local_mcp
        return local_mcp.command(args, display, size)
    if args.command == 'local':
        return local_control.command(args, display, size)
    if args.command == 'tui':
        from . import tui
        return tui.run(args, display, size)
    if args.command == 'demo':
        if args.local:
            from . import local_demo
            return local_demo.command(args, display, size)
        if args.output:
            raise InputProblem('invalid_arguments')
        demo(display)
        return 0
    if args.command == 'doctor':
        volume = DiskProbe().directory(args.directory, writable=True)
        preflight_workspace(args.directory)
        ca_count = ssl.create_default_context().cert_store_stats()['x509_ca']
        # OpenSSL loads capath certificates only on demand during a handshake.
        if not ca_count and not ssl.get_default_verify_paths().capath:
            raise InputProblem('empty_ca_store', 'manual_review')
        display.result({'status': 'local_ready', 'python': sys.version.split()[0],
                        'free_bytes': volume.free, 'ca_count': ca_count})
        return 0
    if args.command == 'status':
        previous = None
        while True:
            view = client.request(args.api, args.token_file, args.order)
            if view != previous:
                display.order(view)
                previous = view
            if not args.watch or view['state'] not in ('ready', 'admitting'):
                return 2 if view['state'] == 'held' else 0
            time.sleep(3)

    if args.command == 'check':
        manifest = local_jobs.local_manifest(args.manifest)
        report = local_jobs.assess_local(manifest)
    else:
        manifest = load_manifest(args.manifest)
        report = assess(manifest)
    if report['status'] == 'accepted':
        entries = manifest['files']
        report['total_bytes'] = sum(e['size'] for e in entries)
    if args.command == 'check' or report['status'] != 'accepted':
        display.result(report)
        return {'accepted': 0, 'rejected': 1, 'manual_review': 2}[report['status']]
    if args.command == 'submit':
        display.result(client.request(args.api, args.token_file, args.order, manifest))
        return 0

    if not 0 < args.timeout <= 2**31-1:
        raise InputProblem('invalid_download_budget')
    if any(e['size'] > args.max_file_bytes for e in entries):
        raise InputProblem('file_budget_exceeded', 'manual_review')
    if not display.json:
        print(display.title('Local download'))
    files = []
    for event in download_batch(entries, args.output_dir, args.max_file_bytes, BackendNeeds.source_only(),
                                timeout=args.timeout, progress=display.progress):
        if event.get('status') == 'source_verified':
            files.append(event)
            display.lines = 0
    display.result({'status': 'source_verified', 'total_bytes': report['total_bytes'],
                    'files': files})
    return 0


def main(argv=None):
    p = parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = p.parse_args(argv)
    except InputProblem:
        if '--json' in argv:
            verb = next((a for a in argv if a not in ('--json', '--no-color', '--version')), '')
            output = sys.stderr if verb == 'mcp' else sys.stdout
            print(json.dumps(dict(schema_version=1, status='rejected', reason='invalid_arguments')),
                  file=output)
        else:
            print(f"{invocation()}  /  Invalid arguments. Try {invocation()} COMMAND --help.", file=sys.stderr)
        return 2
    display = Display(args)
    if args.version:
        print(json.dumps(dict(schema_version=1, version=VERSION)) if display.json
              else 'fast-transfer ' + VERSION)
        return 0
    if args.command is None:
        if display.json:
            commands = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
            print(json.dumps(dict(schema_version=1, version=VERSION, commands=list(commands.choices),
                                  shortcuts={**SHORTCUTS, "status @ID": "status"})))
            return 0
        print(display.title(VERSION))
        print('    Public data transfers\n')
        print(f'    Try offline  {display.program} demo --local')
        print(f'    Check setup  {display.program} doctor\n')
        for command, label in [
                ('plan INPUT', 'Preview files, size and missing evidence'),
                ('get INPUT -o DIR', 'Download to a new local job'),
                ('jobs', 'List jobs and copy an @ID'),
                ('board', 'Full-screen terminal dashboard'),
                ('web', 'Private browser dashboard'),
                ('status @ID --watch', 'Follow a local job'),
                ('verify @ID', 'Check files on disk'),
                ('deliver @ID', 'Preview delivery to a destination'),
                ('mcp', 'Connect an AI client over stdio')]:
            print('    ' + display.paint(f'{command:<22}') + label)
        print(f'\n    Commands  {display.program} --help   /   {display.program} local --help')
        print('    Automation  --json   /   Private orders  submit, status ORDER_ID, tui')
        return 0
    try:
        return run(args, display)
    except KeyboardInterrupt:
        if display.json:
            print(json.dumps(dict(schema_version=1, status='interrupted', reason='client_interrupted')))
        elif getattr(args, 'watch', False):
            print('   Stopped watching. The worker keeps running independently.')
        elif getattr(args, 'action', '') in ('run', 'resume', 'retry') or args.command == 'get':
            print('   Check local status DIR and use local resume DIR for interrupted jobs.')
        return 130
    except InputProblem as exc:
        display.result({**getattr(exc, 'intake_report', {}), 'status': exc.status, 'reason': exc.code})
        return 2 if exc.status == 'manual_review' else 1
    except FileNotFoundError:
        reason = 'job_directory_missing' if args.command == 'local' else 'local_io_or_network_failure'
        display.result({'status': 'manual_review', 'reason': reason})
        return 2
    except FileExistsError:
        display.result({'status': 'rejected', 'reason': 'output_exists'})
        return 1
    except (OSError, http.client.HTTPException, ValueError, RecursionError, OverflowError):
        display.result({'status': 'manual_review', 'reason': 'local_io_or_network_failure'})
        return 2


if __name__ == '__main__':
    sys.exit(main())
