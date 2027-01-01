# 第一次在服务器上使用 fast-transfer

先用两个小文本练习登记、运行、看进度和验收。你只需要 Linux、Python 3.10 以上版本和可执行的单文件客户端。整个练习不需要账号、密钥、仓库示例或网络。

## 复制到终端运行

把第一行改成你手上的客户端路径。以下脚本在 `/tmp` 下创建私有临时目录，临时切换工作目录、HOME 和任务索引，结束时自动清理。它不会碰你已有的任务。

```sh
ft=./dist/fast-transfer
python3 -ISB - "$ft" <<'PY'
import hashlib, json, os, subprocess, sys, tempfile
from pathlib import Path

tool = Path(sys.argv[1]).resolve(strict=True)
with tempfile.TemporaryDirectory(prefix="ft-practice-", dir="/tmp") as work:
    root = Path(work)
    env = dict(os.environ, HOME=work, XDG_STATE_HOME=str(root / "state"))

    def run(*args):
        print("\n$ ft", *args, flush=True)
        subprocess.run([tool, *args], cwd=root, env=env, check=True)

    run("doctor", ".")
    source = {
        "access": "public", "version": "practice-1",
        "record_url": "https://example.invalid/record",
        "checksum_url": "https://example.invalid/checksums",
        "redistribution": {"status": "reviewed",
            "basis_url": "https://example.invalid/terms", "note": "Synthetic text"}
    }
    samples = {"a.txt": b"alpha\n", "b.txt": b"beta\n"}
    files = [{"name": name, "size": len(data),
              "url": "https://example.invalid/" + name,
              "sha256": hashlib.sha256(data).hexdigest(), "source": source}
             for name, data in samples.items()]
    (root / "manifest.json").write_text(json.dumps({"schema_version": 1, "files": files}))

    run("local", "submit", "manifest.json", "-o", "batch")
    run("local", "list")
    # 预置全部内容。运行时客户端从本地读取并核验，不需要请求占位网址。
    for name, data in samples.items():
        path = root / "batch" / name
        path.write_bytes(data)
        path.chmod(0o600)

    run("local", "run", "batch")
    run("local", "list")
    run("local", "tui", "--once")
    run("local", "verify", "batch")
PY
```

## 怎么知道成功了

| 看到的命令 | 要看什么 |
| --- | --- |
| `ft doctor .` | 检查 Python、证书和预留磁盘空间。即使练习只有 11 字节，也会检查空间余量。 |
| `ft local submit manifest.json -o batch` | 返回 `READY` 和 `@ID`。清单已登记，尚未开始处理。输出目录由客户端创建。 |
| `ft local list` | 首次应显示 `ready` 和 0/2，运行后应显示 `complete` 和 2/2。 |
| `ft local run batch` | 复核预置的两个文件。成功时可看到 `COMPLETE` 和 11 B。 |
| `ft local tui --once` | 输出一次本地任务快照。去掉 `--once` 可以在交互终端打开[多任务面板](local-board.md)。 |
| `ft local verify batch` | 从磁盘重新计算摘要，显示 2/2 通过。此命令不会修改任务记录。 |

输出中的 `ft` 代表第一行指定的程序。脚本结束后临时文件和练习任务一起清理，回到自己的终端查询时不会继续显示。

## 换成自己的公开文件

准备符合[清单格式](mvp-input-contract.md)的真实来源、文件名、长度和摘要。省略练习中预置文件的步骤。用 `"$ft" check manifest.json` 离线检查，再用 `"$ft" local submit manifest.json -o batch` 登记。请选一个尚不存在的目录。

确认允许服务器直连这些公开 HTTPS 来源后，执行 `"$ft" local run batch -b` 在后台启动，再用 `"$ft" local status batch --watch` 看进度。按 Ctrl+C 结束观察，后台任务继续。暂停、恢复和失败补传见[本地清单任务](local-jobs.md)。
