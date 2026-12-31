"""Build a verified seven-file overlay without writing into the source tree."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
REVISIONS = json.loads((HERE / "revisions.json").read_text())
REPLACEMENTS = {
    "fast_transfer/r2_precreate_cleanup.py": HERE.parents[1]
    / "fast_transfer/r2_precreate_cleanup.py",
    "tests/test_r2_precreate_cleanup.py": HERE / "legacy_cases.py",
}


def read_files(root):
    files = {}
    for name in REVISIONS["new"]:
        path = root / name
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("symlink in input")
        if name in REPLACEMENTS and not path.exists():
            continue
        if not path.is_file() or path.stat().st_size > 1024**2:
            raise ValueError("missing or invalid source file")
        files[name] = path.read_bytes()
    return files


def digests(files):
    return {name: sha256(content).hexdigest() for name, content in files.items()}


def write_files(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with path.open("xb") as target:
            target.write(content)


def stage(source, destination):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("expected a local source directory")
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError("output must be outside the source directory")
    files = read_files(source)
    hashes = digests(files)
    matches = [v for v in ("base", "v1", "v2") if hashes == REVISIONS[v]]
    if len(matches) != 1:
        raise ValueError("unknown or mixed legacy revision")
    (version,) = matches
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        write_files(work, {name: files[name] for name in REVISIONS["base"]})
        # Zero-context deltas are valid only for the byte-exact snapshots above.
        for step in ["v2"] if version == "v2" else [version, "v2"]:
            subprocess.run(
                [
                    "git",
                    "apply",
                    "--no-index",
                    "--unidiff-zero",
                    "--whitespace=error",
                    str(HERE / (step + ".patch")),
                ],
                cwd=work,
                check=True,
                env={
                    "PATH": os.defpath,
                    "GIT_CEILING_DIRECTORIES": str(work.parent),
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
            )
        write_files(work, {name: path.read_bytes() for name, path in REPLACEMENTS.items()})
        output = read_files(work)
        if digests(output) != REVISIONS["new"]:
            raise ValueError("overlay digest mismatch")
        for name, content in output.items():
            compile(content, name, "exec")
    destination.mkdir(mode=0o700)
    write_files(destination, output)
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps({"input": stage(args.source, args.destination), "overlay": "verified"}))
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
