"""Bundle the allowlisted client with its Python runtime for Linux x86_64 or ARM64."""

import argparse
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile


SCRIPTS = Path(__file__).resolve().parent
PYINSTALLER = "6.20.0"
ELF_MACHINES = {"x86_64": 62, "aarch64": 183}


def inspect_bundle(binary, modules):
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(binary))
    names = set(archive.open_embedded_archive("PYZ.pyz").toc)
    expected = {"fast_transfer" if name == "__init__" else "fast_transfer." + name for name in modules}
    actual = {name for name in names if name.partition(".")[0] == "fast_transfer"}
    if actual != expected:
        raise SystemExit("Packaged client modules differ from the single-file allowlist.")
    if any(name.partition(".")[0] in ("boto3", "botocore") for name in names):
        raise SystemExit("Unexpected optional SDK in the native package.")
    data = {name for name, record in archive.toc.items() if record[-1] == "x"}
    allowed = {"base_library.zip"}
    if "local_ssh" in modules:
        allowed.add("fast_transfer/local_ssh.py")
    if data != allowed:
        raise SystemExit("Packaged data differs from the native allowlist.")


def build(output):
    machine = platform.machine()
    if sys.platform != "linux" or machine not in ELF_MACHINES or sys.version_info < (3, 10):
        raise SystemExit("Build on Linux x86_64 or ARM64 with Python 3.10 or newer.")
    if os.path.lexists(output):
        raise SystemExit("Choose a new --output path. The existing file was left intact.")
    try:
        installed = metadata.version("pyinstaller")
    except metadata.PackageNotFoundError:
        installed = None
    if installed != PYINSTALLER:
        raise SystemExit(f"Use an isolated environment with pyinstaller=={PYINSTALLER}.")

    modules = runpy.run_path(str(SCRIPTS / "build-client.py"))["MODULES"]
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ft-native-", dir=output.parent) as tmp:
        work = Path(tmp).absolute()
        source = work / "src"
        package = source / "fast_transfer"
        package.mkdir(parents=True)
        for name in modules:
            shutil.copyfile(SCRIPTS.parent / "fast_transfer" / f"{name}.py", package / f"{name}.py")
        entry = source / "native-entry.py"
        shutil.copyfile(SCRIPTS / entry.name, entry)
        env = dict(
            PATH=os.defpath, HOME=str(work), TMPDIR=str(work), LANG="C.UTF-8",
            PYINSTALLER_CONFIG_DIR=str(work / "cache"), XDG_CACHE_HOME=str(work / "cache"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        args = [
            sys.executable, "-IB", "-m", "PyInstaller", "--onefile", "--noupx",
            "--name", "ft", "--log-level", "WARN", "--paths", str(source),
            "--hidden-import", "curses", "--hidden-import", "_curses",
        ]
        for name in modules:
            if name != "__init__":
                args.extend(["--hidden-import", f"fast_transfer.{name}"])
        for dependency in ("boto3", "botocore", "pip", "setuptools", "tkinter"):
            args.extend(["--exclude-module", dependency])
        if "local_ssh" in modules:
            # The SSH receiver sends its fixed Python source via inspect.getsource.
            args.extend(["--add-data", f"{package / 'local_ssh.py'}:fast_transfer"])
        subprocess.run([*args, entry], cwd=work, env=env, check=True)

        binary = work / "dist/ft"
        with binary.open("rb") as stream:
            header = stream.read(20)
        if (len(header) != 20 or header[:7] != b"\x7fELF\x02\x01\x01"
                or int.from_bytes(header[18:20], "little") != ELF_MACHINES[machine]):
            raise SystemExit("The executable architecture differs from the builder.")
        inspect_bundle(binary, modules)
        binary.chmod(0o700)
        # Ensure that a missing system Python cannot be masked by the builder.
        env.update(PATH=str(work / "empty-path"), XDG_STATE_HOME=str(work / "state"), TERM="dumb")
        version = subprocess.check_output(
            [binary, "--version", "--json"], cwd=work, env=env, timeout=30
        )
        if not isinstance(json.loads(version).get("version"), str):
            raise SystemExit("The packaged client did not return a version.")
        os.link(binary, output)
    print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path, help="new Linux executable for the build host architecture")
    try:
        build(parser.parse_args().output)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Native build failed ({type(exc).__name__}). Check the build log and output directory.")
