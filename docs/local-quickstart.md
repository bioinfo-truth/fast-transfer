# 第一次在服务器上使用 fast-transfer

在 Linux x86_64 或 ARM64 上可使用[自带运行时的单文件程序](native-client.md)。使用 Python 版本需要 Linux 和 Python 3.10 以上版本。下文把可执行文件称为 `./ft`。两种版本都可以完全离线试用。

## 一条命令完成第一次核验

```sh
./ft demo --local
```

命令在临时目录创建任务和两个文本文件，执行实际的本地检查、登记校验结果并从磁盘复验。看到 `2/2 verified` 和 `11 B` 后练习结束，临时文件会自动清理，任务不会留在列表里。只使用 `demo` 则演示既有订单的进度画面。

想在看板或浏览器里继续操作，请给练习指定一个**新目录**。

```sh
./ft demo --local -o practice
./ft jobs
./ft label practice "本地练习 01"
./ft board --once
./ft verify practice --json
./ft web
```

`web` 会在当前终端显示私有访问链接，默认只读。按 Ctrl+C 关闭。另见[浏览器使用方法](local-web.md)。在 `jobs` 显示的 ID 前保留 `@`，例如 `./ft status @123456789abc --watch`。练习任务只校验本地文件，删掉文件后补传也不会访问网络。

| 常用简写 | 完整命令 |
| --- | --- |
| `jobs` 和 `board` | `local list` 和 `local tui` |
| `status @ID` | `local status @ID`。按目录查询时使用 `local status DIR` |
| `run`、`pause`、`resume`、`retry`、`cancel` | `local` 加同名操作和 `DIR` 或 `@ID` |
| `verify`、`report`、`deliveries`、`label`、`register` | 复用同名 `local` 子命令的参数和返回值 |

私有订单仍使用 `submit`、`status ORDER_ID` 和 `tui`。所有简写通过同一套参数检查。裸命令加 `--json` 可以查询命令和简写列表。

## 逐步观察登记、执行和验收

想自己创建清单时，可在装有 Python 的服务器上用下面的脚本逐步演练。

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
