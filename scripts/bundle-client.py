"""Package a pre-verified Linux executable and a fresh zipapp for offline installation."""

import argparse
import ast
import contextlib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = (
    "scripts/install-client.sh", "scripts/deploy-client.py",
    "deploy/client/README.md", "deploy/client/compose.yaml", "deploy/client/compose.download.yaml",
    "deploy/client/image/.dockerignore", "deploy/client/image/Dockerfile",
    "deploy/client/image/entrypoint.py", "tests/support/check_client_compose.py",
    "docs/images/fast-transfer-console.png",
    "docs/install-client.md", "docs/deploy-client.md", "docs/native-client.md", "docs/source-plans.md",
) + tuple("docs/local-" + name + ".md" for name in (
    "archive", "board", "catalog", "copy", "delivery", "jobs", "links", "mcp",
    "quickstart", "ranges", "report", "s3", "ssh", "web",
))
ARCH = {"Linux x86_64 ELF": "x86_64", "Linux ARM64 ELF": "arm64"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular file")
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("empty or oversized input")
    return data


def revision():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()

    head = git("rev-parse", "--verify", "HEAD")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("build from a clean tracked revision")
    return head


def readme(meta):
    site = "https://github.com/bioinfo-truth/fast-transfer/tree/" + meta["revision"]
    return f"""# fast-transfer · Linux {meta['arch']} · {meta['version']}

[开发候选源码]({site})。先用可信渠道提供的归档摘要核对下载，再解压到新目录。包内清单可检查解压后的文件。原生版需要兼容的 Linux 和 glibc，`ft.pyz` 可用于装有 Python 3.10+ 的 Linux。

```sh
sha256sum -c SHA256SUMS
./ft --version
./ft demo --local
```

离线练习会核验两份合成文本，共 11 字节。想保留结果时，在可写目录选择新任务名。

```sh
./ft demo --local -o practice
./ft label practice "练习 01"
./ft jobs
./ft board --once
./ft verify practice --problems-only
```

在交互终端运行 `./ft web` 进入只读控制台，按 Ctrl+C 退出。会话链接应仅供本人使用。
预览安装可运行 `sh scripts/install-client.sh --client ./ft`。确认来源、摘要和版本后再按[安装与回滚](docs/install-client.md)切换，原有任务与索引保留。

[快速上手](docs/local-quickstart.md) · [Web](docs/local-web.md) · [SSH 部署](docs/deploy-client.md) · [容器](deploy/client/README.md) · [MCP](docs/local-mcp.md)

本包没有账户配置。原生版未内置 boto3，依赖该 SDK 的交付与签名需另备环境。可选的隔离格式转换需要 Python 版及相关工具。接入远端之前请确认目标、权限和费用。
""".encode()


def collect(args, rev):
    native = read(args.native, 128 * 1024**2)
    if digest(native) != args.sha256:
        raise ValueError("native SHA-256 mismatch")
    deploy = runpy.run_path(str(ROOT / "scripts/deploy-client.py"))
    arch = ARCH.get(deploy["package_kind"](native[:64]))
    if not arch:
        raise ValueError("expected a Linux x86_64 or ARM64 executable")
    deploy["receiver"]()  # also check the companion installer pin
    tree = ast.parse((ROOT / "fast_transfer/cli.py").read_bytes())
    version, = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in n.targets)]
    if not re.fullmatch(r"[a-zA-Z0-9.+_-]{1,64}", version):
        raise ValueError("invalid client version")
    files = {name: read(ROOT / name, 1024**2) for name in INCLUDE}
    # The source guides also link to tests and legacy input specifications.
    # Point these to the exact revision instead of shipping the checkout.
    blob = f"https://github.com/bioinfo-truth/fast-transfer/blob/{rev}/".encode()
    for name, data in files.items():
        if name.startswith("docs/") and name.endswith(".md"):
            files[name] = (data.replace(b"](../tests/", b"](" + blob + b"tests/")
                           .replace(b"](../fast_transfer/", b"](" + blob + b"fast_transfer/")
                           .replace(b"](mvp-input-contract.md)", b"](" + blob + b"docs/mvp-input-contract.md)")
                           .replace(b"./dist/fast-transfer", b"./ft"))
    files["ft"] = native
    files["notices/Python-LICENSE.txt"] = read(args.python_license, 1024**2)
    files["notices/PyInstaller-COPYING.txt"] = read(args.pyinstaller_license, 1024**2)
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
        target = Path(tmp) / "ft.pyz"
        runpy.run_path(str(ROOT / "scripts/build-client.py"))["build"](target)
        files["ft.pyz"] = target.read_bytes()
    files["deploy/client/image/fast-transfer"] = files["ft.pyz"]
    meta = dict(revision=rev, arch=arch, version=version, native_sha256=args.sha256,
                zipapp_sha256=digest(files["ft.pyz"]))
    files["BUILD.json"] = (json.dumps(meta, sort_keys=True) + "\n").encode()
    files["README.md"] = readme(meta)
    files["SHA256SUMS"] = "".join(
        f"{digest(data)}  {name}\n" for name, data in sorted(files.items())
    ).encode()
    return meta, files


def pack(output, meta, files):
    folder = f"fast-transfer-linux-{meta['arch']}-{meta['revision'][:7]}"
    with tempfile.NamedTemporaryFile(dir=output.parent) as tmp:
        with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", mtime=0, compresslevel=6) as gz:
            with tarfile.open(mode="w|", fileobj=gz, format=tarfile.USTAR_FORMAT) as tar:
                for name, data in sorted(files.items()):
                    info = tarfile.TarInfo(f"{folder}/{name}")
                    info.mode = 0o700 if name in ("ft", "ft.pyz", "scripts/install-client.sh") else 0o600
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.seek(0)
        sha = digest(tmp.read())
        os.link(tmp.name, output)
    return sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", required=True, type=Path)
    parser.add_argument("--sha256", required=True, type=str.lower, help="trusted native build digest")
    parser.add_argument("--python-license", required=True, type=Path)
    parser.add_argument("--pyinstaller-license", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new .tar.gz in an existing directory")
    args = parser.parse_args()
    try:
        rev = revision()
        meta, files = collect(args, rev)
        if revision() != rev:
            raise ValueError("checkout changed while packaging")
        sha = pack(args.output, meta, files)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Cannot create client bundle ({exc}).")
    print(f"{sha}  {args.output}")


if __name__ == "__main__":
    main()
