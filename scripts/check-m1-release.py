"""Build and test a committed relay revision locally. Never install or start services."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO = Path(__file__).resolve().parents[1]
PYTHON = (sys.executable, "-ISB")
BUILDER = "scripts/build-relay-release.py"
ISOLATED = "tests/support/run_workflow_isolated.py"
LOOPBACK = "tests/support/run_local_sse.py"
HELPER = "scratch/official-sdk-reuse-20261111/ft-sdk-codec"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(cwd, *args):
    result = subprocess.run(
        args,
        cwd=cwd,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(cwd.parent / "home"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=600,
    )
    if result.returncode:
        raise SystemExit(result.stdout[-4000:] or "command failed")
    return result.stdout.strip()


def suite(root, *args):
    output = run(root, *PYTHON, *args)
    match = re.search(r"^Ran ([1-9][0-9]*) tests? in [^\n]+\n\nOK$", output, re.MULTILINE)
    if not match or "skipped=" in output:
        raise SystemExit("incomplete test run\n" + output[-1000:])
    return int(match[1])


def package(root, output, revision, name, *options):
    stage = root.parent / ("release" if name == "relay" else name)
    info = json.loads(run(root, *PYTHON, BUILDER, *options, stage))
    if info["revision"] != revision:
        raise SystemExit("release revision changed")
    archive = output / f"fast-transfer-{name}-{revision[:7]}.tar.gz"
    with (
        archive.open("xb") as target,
        gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as tar,
    ):
        for path in [stage, *sorted(stage.rglob("*"))]:
            item = tar.gettarinfo(str(path), arcname=str(path.relative_to(stage.parent)))
            item.uid = item.gid = item.mtime = 0
            item.uname = item.gname = ""
            if item.isdir():
                tar.addfile(item)
            elif item.isfile():
                with path.open("rb") as stream:
                    tar.addfile(item, stream)
            else:
                raise SystemExit("unexpected payload type")
    extracted = root.parent / "extracted"
    with tarfile.open(archive) as tar:
        tar.extractall(extracted, filter="data")
    verified = json.loads(run(root, *PYTHON, BUILDER, *options, "--verify", extracted / stage.name))
    if verified != info:
        raise SystemExit("archive verification failed")
    return dict(info, archive=archive.name, sha256=digest(archive))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new private output directory")
    parser.add_argument(
        "--full", action="store_true", help="include the pinned SDK and local SSE suites"
    )
    args = parser.parse_args()
    os.umask(0o077)
    if args.destination.exists() or args.destination.is_symlink():
        parser.error("destination already exists")
    revision = run(REPO, "git", "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="ft-release-") as temp:
        work = Path(temp)
        (work / "home").mkdir()
        root = work / "checkout"
        run(work, "git", "clone", "--local", "--no-hardlinks", "--no-checkout", REPO, root)
        run(root, "git", "checkout", "-q", "--detach", revision)
        report = dict(revision=revision, python=sys.version.split()[0], mode="relay")
        if args.full:
            expected = json.loads((root / "docs/validation/sdk-codec-2026-11-11.json").read_bytes())
            helper = root / HELPER
            helper.parent.mkdir(parents=True, exist_ok=True)
            if not (REPO / HELPER).is_file():
                raise SystemExit("full suite requires the pinned SDK helper")
            shutil.copyfile(REPO / HELPER, helper)
            if digest(helper) != expected["helper_sha256"]:
                raise SystemExit("unexpected SDK helper digest")
            helper.chmod(0o500)
            report.update(mode="full", helper_sha256=expected["helper_sha256"])
        pattern = "tests/test_*.py" if args.full else "tests/test_ft*.py"
        modules = [
            Path(p).stem
            for p in run(root, "git", "ls-files", pattern).splitlines()
            if p != "tests/test_mcp_local_http.py"
        ]
        if not modules:
            raise SystemExit("missing test modules")
        report["network_denied"] = suite(root, ISOLATED, *modules)
        report["relay_https"] = suite(root, LOOPBACK, "--relay")
        if args.full:
            report["local_sse"] = suite(root, LOOPBACK)
        report["rehearsal"] = suite(root, ISOLATED, "support.rehearse_relay_release")
        if run(root, "git", "status", "--porcelain"):
            raise SystemExit("test checkout changed")
        args.destination.mkdir(parents=True, mode=0o700)
        report["relay"] = package(root, args.destination, revision, "relay")
        report["operator"] = package(
            root, args.destination, revision, "operator", "--operator-only"
        )
        (args.destination / "SHA256SUMS").write_text(
            "".join(
                report[k]["sha256"] + "  " + report[k]["archive"] + "\n"
                for k in ("relay", "operator")
            )
        )
        summary = json.dumps(report, sort_keys=True, indent=2)
        (args.destination / "verification.json").write_text(summary + "\n")
        print(summary)


if __name__ == "__main__":
    main()
