"""Exercise an already built, trusted fast-transfer-client:local on a local Docker socket."""

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

BASE = Path(__file__).resolve().parents[2] / "deploy/client/compose.yaml"
IMAGE = "fast-transfer-client:local"


def require(condition, reason):
    if not condition:
        raise SystemExit(reason)


def check(root, socket):
    for name in ("input", "jobs", "state", "home"):
        (root / name).mkdir(mode=0o700)
    env = dict(
        PATH=os.environ.get("PATH", os.defpath), HOME=str(root / "home"),
        FT_UID=str(os.geteuid()), FT_GID=str(os.getegid()), FT_WORKSPACE=str(root),
    )
    project = "ftcheck-" + secrets.token_hex(6)
    calls = 0

    def docker(step, *args, code=0):
        try:
            result = subprocess.run(
                ["docker", "--host", f"unix://{socket}", *args], cwd=root, env=env,
                capture_output=True, stdin=subprocess.DEVNULL, timeout=120, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SystemExit(f"{step}_unavailable_or_timed_out") from None
        require(result.returncode == code, f"{step}_failed (exit {result.returncode})")
        return result.stdout.strip()

    def image():
        return docker("local_image", "image", "inspect", "--format", "{{.Id}}", IMAGE)

    def run(*args, reason=None):
        nonlocal calls
        data = docker(
            args[0], "compose", "--env-file", "/dev/null", "--project-name", project,
            "-f", str(BASE), "run", "--rm", "--pull", "never", "--no-deps", "-T",
            "ft", *args, "--json", code=2 if reason else 0,
        )
        try:
            row = json.loads(data)
        except (ValueError, UnicodeError):
            raise SystemExit(f"{args[0]}_invalid_json") from None
        require(isinstance(row, dict) and row.get("reason") == reason, f"{args[0]}_unexpected_result")
        calls += 1
        return row

    before = image()
    require(before.startswith(b"sha256:"), "expected_prebuilt_image")
    transient = run("demo", "--local")
    require(
        transient.get("verified_bytes") == 11 and transient.get("registered") is False
        and not any((root / "jobs").iterdir()), "transient_demo_failed",
    )
    first = run("demo", "--local", "-o", "trial")
    require(
        first.get("registered") and first.get("state") == "complete"
        and first.get("completed") == 2 and first.get("verified_bytes") == 11
        and first.get("downloaded_bytes") == 0, "offline_demo_failed",
    )
    job_id = first["job_id"]
    run("label", "trial", "Compose test")
    items = run("jobs").get("jobs")
    require(
        isinstance(items, list) and len(items) == 1 and items[0].get("job_id") == job_id
        and items[0].get("label") == "Compose test",
        "job_not_persisted",
    )
    run("retry", "trial", "-b", reason="container_foreground_required")
    run("retry", "trial", reason="container_download_disabled")
    report = run("verify", "@" + job_id, "--problems-only")
    require(report.get("state") == "complete" and report.get("files") == [], "recheck_failed")
    require(image() == before, "image_changed")
    return dict(status="passed", containers=calls, files=2, verified_bytes=11, image=before.decode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, default=Path("/var/run/docker.sock"))
    args = parser.parse_args()
    require(sys.flags.isolated and sys.flags.no_site, "use python3 -ISB")
    require(os.geteuid() and os.getegid(), "run_as_non_root")
    require(args.socket.is_absolute() and args.socket.is_socket(), "expected_local_docker_socket")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="ft-compose-") as tmp:
        result = check(Path(tmp), args.socket)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
