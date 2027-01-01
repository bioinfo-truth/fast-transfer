"""Build a reproducible, standalone Python zip application from a small allowlist."""
import argparse
import hashlib
import os
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULES = ('__init__', 'cli', 'source_probe', 'local_demo', 'archive_job', 'local_web', 'web_assets', 'local_delivery', 'local_copy', 'local_s3', 'local_ssh', 'local_links', 'local_archive', 'local_routes', 'segments', 'ena', 'sources', 'local_catalog', 'local_mcp', 'local_board', 'local_report', 'client', 'local_jobs', 'local_control', 'dashboard', 'tui', 'download', 'intake', 'safe_http', 'space')
ENTRY = b"""import sys
if sys.version_info < (3, 10) or sys.platform != 'linux':
    sys.exit('fast-transfer requires Linux and Python 3.10+')
from fast_transfer.cli import main
sys.exit(main())
"""


def build(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=output.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(b'#!/usr/bin/env python3\n')
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr(zipfile.ZipInfo('__main__.py'), ENTRY)
                for name in MODULES:
                    member = f'fast_transfer/{name}.py'
                    source = (ROOT / member).read_bytes()
                    compile(source, member, 'exec')
                    archive.writestr(zipfile.ZipInfo(member), source)
        tmp.chmod(0o755)
        os.replace(tmp, output)
    finally:
        tmp.unlink(missing_ok=True)
    print(f'{hashlib.sha256(output.read_bytes()).hexdigest()}  {output}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'dist' / 'fast-transfer')
    build(parser.parse_args().output)
