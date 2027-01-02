"""Build and test a committed M1 revision locally. Never install or start services."""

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


def run(cwd, *args, timeout=600):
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
        timeout=timeout,
    )
    if result.returncode:
        raise SystemExit(result.stdout[-4000:] or "command failed")
    return result.stdout.strip()


def test_count(output):
    match = re.search(r"^Ran ([1-9][0-9]*) tests? in [^\n]+\n\nOK$", output, re.MULTILINE)
    if not match or "skipped=" in output:
        raise SystemExit("incomplete test run\n" + output[-1000:])
    return int(match[1])


def suite(root, *args):
    return test_count(run(root, *PYTHON, *args))


def window_study(root):
    """Use the unpacked relay with only the study and its local test fixtures."""
    stage = root.parent / "window-study"
    shutil.copytree(root.parent / "extracted" / "release", stage)
    for name in (
        LOOPBACK,
        "tests/support/local_relay_https.py",
        "tests/support/relay_window_study.py",
        "tests/test_ft_relay_delivery.py",
        "tests/test_ft_recovery.py",
    ):
        (stage / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, stage / name)
    report = json.loads(run(stage, *PYTHON, LOOPBACK, "--relay-study"))
    cases = [(s["cut_mib"], s["window_mib"]) for s in report["samples"]]
    expected = [(cut, cap) for cut in (84, 119) for cap in (256, 64, 32, 16)]
    if report["schema"] != "relay-window-study-v1" or cases != expected:
        raise SystemExit("incomplete window study")
    return report


def storage_sdk_suite(root, sdk):
    """Exercise both verified release payloads under an isolated synthetic S3 transport."""
    stage = root.parent / "storage-test"
    shutil.copytree(root.parent / "extracted" / "release", stage)
    # Merge only in this disposable test directory. The relay itself must
    # never have the operator's probe reader on its import path.
    module = "scripts/ft_lifecycle_audit.py"
    shutil.copyfile(root.parent / "extracted" / "operator" / module, stage / module)
    harness = "tests/support/rehearse_storage_api.py"
    (stage / harness).parent.mkdir(parents=True)
    for script in (ISOLATED, harness):
        shutil.copyfile(root / script, stage / script)
    output = run(stage, *PYTHON, harness, sdk)
    versions = re.search(r"^isolated SDK versions ([0-9.]+) ([0-9.]+)$", output, re.MULTILINE)
    if not versions:
        raise SystemExit("missing storage SDK versions")
    return dict(tests=test_count(output), boto3=versions[1], botocore=versions[2])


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

    def private_member(member, destination):
        safe = tarfile.data_filter(member, destination)
        # The data filter clears directory modes, otherwise making them
        # depend on the caller's umask instead of the checked staging tree.
        if safe is not None and member.isdir() and member.mode == 0o700:
            return safe.replace(mode=0o700)
        return safe

    with tarfile.open(archive) as tar:
        tar.extractall(extracted, filter=private_member)
    verified = json.loads(run(root, *PYTHON, BUILDER, *options, "--verify", extracted / stage.name))
    if verified != info:
        raise SystemExit("archive verification failed")
    return dict(info, archive=archive.name, sha256=digest(archive))


# SHA-256 of LICENSE shipped with the same SDK revision as the pinned helper.
SDK_LICENSE_SHA256 = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
TASK_SUITES = (
    "test_task_readback",
    "test_task_cleanup",
    "test_task_handoff",
    "test_delivery",
    "test_task_delivery",
    "test_task_upload",
    "test_task_upload_process",
    "test_task_worker",
    "test_task_retry",
    "test_task_inspect",
    "test_task_recovery",
    "test_stability",
    "test_baidu_protocol",
    "test_sdk_codec",
)


def unpack_task(archive, stage, revision, sdk, expected):
    """Check each member against the build inputs before running the packaged code."""
    stage.mkdir(mode=0o700)
    inventory = {}
    with tarfile.open(archive) as tar:
        for entry in tar:
            name = entry.name
            mode = 0o500 if name == "bin/ft-sdk-codec" else 0o600
            if (
                not entry.isfile()
                or name not in expected
                or name in inventory
                or Path(name).is_absolute()
                or ".." in Path(name).parts
                or entry.mode != mode
            ):
                raise SystemExit("invalid Task archive member")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            target.chmod(mode)
            actual = digest(target)
            if expected[name] is not None and actual != expected[name]:
                raise SystemExit("Task archive input mismatch")
            inventory[name] = {"mode": mode, "sha256": actual}
    if inventory.keys() != expected.keys():
        raise SystemExit("incomplete Task archive")
    manifest_digest = inventory.pop("release.json")["sha256"]
    manifest = json.loads((stage / "release.json").read_bytes())
    if (
        manifest["schema"] != "fast-transfer-release-v1"
        or manifest["revision"] != revision
        or manifest["sdk_commit"] != sdk
        or manifest["architecture"] != "linux-amd64"
        or manifest["files"] != inventory
    ):
        raise SystemExit("Task release manifest mismatch")
    return manifest_digest


def boundary_report(output, count):
    """Reject a skipped study or a report for a smaller, incomplete run."""
    lines = re.findall(r"TASK_STUDY (\{[^\n]+\})", output)
    if test_count(output) != 1 or len(lines) != 1:
        raise SystemExit("missing Task boundary report")
    report = json.loads(lines[0])
    expected = dict(
        schema="task-boundary-v1",
        source_bytes=count * 4 * 1024**2,
        part_bytes=4 * 1024**2,
        confirmed_before_exit=count - 1,
        resumed_parts=[count - 1],
        readback_bytes=count * 4 * 1024**2,
        readback_attempts=2,
        merge_calls=1,
        corrupt_tail_rejected=True,
        cloud_verified=False,
        delivered=False,
    )
    if (
        not isinstance(report, dict)
        or any(type(report.get(k)) is not type(v) or report[k] != v for k, v in expected.items())
        or type(report["resumed_parts"][0]) is not int
        or not isinstance(report.get("sha256"), str)
        or not re.fullmatch("[0-9a-f]{64}", report["sha256"])
        or not isinstance(report.get("md5"), str)
        or not re.fullmatch("[0-9a-f]{32}", report["md5"])
        or any(
            type(report.get(k)) is not int or report[k] <= 0
            for k in (
                "sqlite_upload_sample_peak_bytes",
                "worker_max_rss_kib",
                "source_allocated_bytes",
                "service_allocated_bytes",
                "sqlite_allocated_bytes",
            )
        )
    ):
        raise SystemExit("incomplete Task boundary report")
    return report


def downstream_suite(root, task):
    """Bridge only the unpacked runtimes, rejecting conflicting package files."""
    relay = root.parent / "extracted" / "release"
    stage = root.parent / "downstream"
    shutil.copytree(task, stage)
    for folder in ("scripts", "fast_transfer"):
        for src in (relay / folder).glob("*.py"):
            dst = stage / folder / src.name
            if not dst.exists():
                shutil.copy(src, dst)
            elif digest(src) != digest(dst):
                raise SystemExit("incompatible relay and Task modules")
    for path in (
        "tests/support/rehearse_downstream_failure.py",
        "tests/test_ft_account.py",
        "tests/test_ft_expiry.py",
        "tests/test_ft_recovery.py",
        "tests/test_ft_relay_delivery.py",
    ):
        shutil.copyfile(root / path, stage / path)
    return suite(stage, ISOLATED, "support.rehearse_downstream_failure")


def task_package(root, output, revision, sdk_license, sdk, *, study=False):
    archive = output / f"fast-transfer-task-{revision[:7]}.tar.gz"
    info = json.loads(
        run(
            root,
            *PYTHON,
            "scripts/build-mvp-release.py",
            "--helper",
            root / HELPER,
            "--sdk-license",
            sdk_license,
            "--output",
            archive,
        )
    )
    if info["revision"] != revision or info["archive_sha256"] != digest(archive):
        raise SystemExit("Task release revision or archive changed")
    paths = run(
        root,
        "git",
        "ls-files",
        "fast_transfer",
        "examples/ncbi-ecoli-protein",
        "scripts/baidu-sdk-codec-guard.py",
        "third_party/baidupcs-go/LICENSE",
    ).splitlines()
    expected = {
        p: digest(root / p)
        for p in paths
        if p.endswith((".py", ".json", ".md", ".txt", "/LICENSE"))
    }
    expected.update(
        {
            "bin/ft-sdk-codec": sdk["helper_sha256"],
            "licenses/baidu-drive-sdk-go-LICENSE": SDK_LICENSE_SHA256,
            "launcher.py": None,
            "release.json": None,
            "licenses/SDK-SOURCE.txt": None,
        }
    )
    stage = root.parent / "task"
    manifest = unpack_task(archive, stage, revision, sdk["sdk_commit"], expected)
    if info["files"] != len(expected):
        raise SystemExit("Task release file count mismatch")

    # Only test harnesses and a public fixture come from the checkout. The
    # imported runtime, guard and encoder must come from the actual archive.
    for name in (
        ISOLATED,
        "tests/support/task_upload_process_worker.py",
        "tests/support/task_boundary_study.py",
        "tests/support/task_verification.py",
        "examples/ncbi-ecoli/manifest.json",
        *(f"tests/{module}.py" for module in TASK_SUITES),
    ):
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    helper = stage / HELPER
    helper.parent.mkdir(parents=True)
    shutil.copy(stage / "bin/ft-sdk-codec", helper)
    count = suite(stage, ISOLATED, *TASK_SUITES)
    report = dict(
        archive=archive.name,
        sha256=info["archive_sha256"],
        revision=revision,
        count=len(expected) - 1,
        manifest_sha256=manifest,
        network_denied=count,
        downstream_failure=downstream_suite(root, stage),
    )
    if study:
        result = run(
            stage, *PYTHON, ISOLATED, "support.task_boundary_study.Boundary.test_full", timeout=3600
        )
        report["boundary_study"] = boundary_report(result, 1024)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new private output directory")
    parser.add_argument(
        "--full", action="store_true", help="include the pinned SDK and local SSE suites"
    )
    parser.add_argument(
        "--window-study",
        action="store_true",
        help="compare full-size recovery windows on loopback (requires 6 GiB free in /tmp)",
    )
    parser.add_argument(
        "--task-study",
        action="store_true",
        help="exercise a 4 GiB Task restart on disk (requires --task-sdk-license and 15 GiB free)",
    )
    parser.add_argument(
        "--task-sdk-license",
        type=Path,
        help="also package and retest Task using the pinned SDK LICENSE (requires --full)",
    )
    parser.add_argument(
        "--storage-sdk-dir",
        type=Path,
        help="also test the extracted relay offline using local boto3 dependencies",
    )
    args = parser.parse_args()
    if args.task_study:
        if args.task_sdk_license is None:
            parser.error("--task-study requires --task-sdk-license")
        if shutil.disk_usage(tempfile.gettempdir()).free < 15 * 1024**3:
            parser.error("--task-study requires 15 GiB free in TMPDIR")
    if args.storage_sdk_dir is not None and not args.storage_sdk_dir.is_dir():
        parser.error("expected a local directory with boto3 and its dependencies")
    if args.task_sdk_license is not None:
        if not args.full:
            parser.error("--task-sdk-license requires --full")
        if (
            not args.task_sdk_license.is_file()
            or digest(args.task_sdk_license) != SDK_LICENSE_SHA256
        ):
            parser.error("expected the pinned SDK license")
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
        packages = ["relay", "operator"]
        if args.window_study:
            report["window_study"] = window_study(root)
        if args.storage_sdk_dir is not None:
            report["storage_sdk"] = storage_sdk_suite(root, args.storage_sdk_dir.resolve())
        if args.task_sdk_license is not None:
            report["task"] = task_package(
                root,
                args.destination.resolve(),
                revision,
                args.task_sdk_license.resolve(),
                expected,
                study=args.task_study,
            )
            packages.append("task")
        (args.destination / "SHA256SUMS").write_text(
            "".join(report[k]["sha256"] + "  " + report[k]["archive"] + "\n" for k in packages)
        )
        summary = json.dumps(report, sort_keys=True, indent=2)
        (args.destination / "verification.json").write_text(summary + "\n")
        print(summary)


if __name__ == "__main__":
    main()
