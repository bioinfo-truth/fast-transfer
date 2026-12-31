"""Stage or verify one immutable controller / range worker release. No service changes."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = (
    "ft206_relay",
    "ft_account",
    "ft_cleanup",
    "ft_dynamic",
    "ft_environment",
    "ft_public_worker",
    "ft_queue",
    "ft_recovery",
    "ft_relay_status",
    "ft_reserve",
    "ft_url",
    "ft_window",
)
FILES = (
    *(f"scripts/{name}.py" for name in SCRIPTS),
    *(f"fast_transfer/{name}.py" for name in ("__init__", "intake", "safe_http")),
    "systemd/ft-r2-cleanup.service",
    "systemd/ft-r2-cleanup.timer",
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO)


def manifest(revision):
    files = {name: hashlib.sha256(git("show", f"{revision}:{name}")).hexdigest() for name in FILES}
    return dict(schema="fast-transfer-relay-v1", revision=revision, files=files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    revision = git("rev-parse", "HEAD").decode().strip()
    root = args.destination
    data = manifest(revision)
    summary = json.dumps(data, indent=2, sort_keys=True).encode() + b"\n"
    if not args.verify:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name in FILES:
            path = root / name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_bytes(git("show", f"{revision}:{name}"))
        (root / "release.json").write_bytes(summary)
    paths = list(root.rglob("*"))
    if (
        root.is_symlink()
        or any(x.is_symlink() for x in paths)
        or {str(x.relative_to(root)) for x in paths if not x.is_dir()}
        != set(FILES) | {"release.json"}
        or (root / "release.json").read_bytes() != summary
    ):
        sys.exit("unexpected-release-layout")
    for name, want in data["files"].items():
        src = (root / name).read_bytes()
        if hashlib.sha256(src).hexdigest() != want:
            sys.exit(f"release-mismatch {name}")
        if name.endswith(".py"):
            compile(src, name, "exec")
    print(
        json.dumps(
            dict(
                revision=revision,
                count=len(FILES),
                manifest_sha256=hashlib.sha256(summary).hexdigest(),
            )
        )
    )


if __name__ == "__main__":
    main()
