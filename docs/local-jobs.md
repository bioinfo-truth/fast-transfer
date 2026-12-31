# M2 本地清单任务

开发候选 `0.4.0-dev`。适用于 Linux 和 Python 3.10 以上版本，依赖标准库。使用受信任的本地文件系统，需要支持目录锁、原子改名和同卷硬链接。构建单文件客户端后可复制到其他目录执行。

```sh
python3 -ISB scripts/build-client.py --output ./dist/fast-transfer
./dist/fast-transfer local --help
./dist/fast-transfer local submit examples/ncbi-ecoli-protein/manifest.json -o ./batch
./dist/fast-transfer local status ./batch --json
```

以上命令只访问本机。提交时须指定**尚不存在的目录**，父目录须已存在。使用原有公开文件清单契约，最多 100 个文件，单文件默认 1 GiB，超时默认每文件 1800 秒。提交时可设 `--max-file-bytes` 和 `--timeout`。按整批大小做空间预检，执行时继续按文件和写入进度检查。预检不锁定磁盘空间。

## 执行与控制

只在确认清单和本机直连公开 HTTPS 源的权限后执行下载。该命令独立于私有订单服务。顶层 `submit` 和 `status` 仍是私有订单命令，原有中转订单不会自动转入本地下载。

| 命令 | 作用 |
| --- | --- |
| `fast-transfer local run ./batch` | 前台执行已提交的任务，独占该目录的执行锁。 |
| `fast-transfer local status ./batch --json` | 读取一次本地记录。可由脚本轮询，不发起下载或清理。 |
| `fast-transfer local pause ./batch` | 可在另一终端请求暂停。正在等待网络响应时须等待读取返回或超时。 |
| `fast-transfer local resume ./batch` | 恢复已暂停或意外中断的任务，在前台执行。 |
| `fast-transfer local retry ./batch` | 复核部分完成、失败或已完成任务，仅下载缺失文件。 |
| `fast-transfer local cancel ./batch` | 请求终止，保留已核验文件和本地记录。取消后不能再启动此任务。 |

恢复粒度为文件。中途停止的文件从头下载。客户端将清单快照、设置、逐文件结果和未完成的临时文件保存在私有的 `.ft/` 下，请勿手动编辑或放入其他文件。临时文件通过长度和清单摘要校验后才发布到输出目录，不覆盖同名文件。恢复时对现有文件重新计算摘要，冲突时报告失败并保留原文件。核对冲突后可另行移走不匹配的文件再重试。

## 脚本约定

加 `--json` 时，每条成功解析的命令输出一份 JSON 快照或错误对象。目录是命令参数，`job_id` 是本次提交的稳定标识。快照包含 `schema_version`、`state`、`completed`、`total`、`failed`、`verified_bytes`、`total_bytes`、`active`、`current_bytes` 和 `files`。活动文件索引从 0 开始，空闲时为 null。当前字节数也可能来自本地复核，不能当作已核验字节或网络速度。逐文件失败原因见 `files[].reason`。

- `ready` 等待启动，`running` 正在执行。收到 `pausing` 或 `cancelling` 后继续查询，直到出现 `paused` 或 `cancelled`。执行进程消失后，`interrupted` 可用 resume，`cancel_pending` 需再次执行 cancel 确认停止。
- `partial` 表示部分通过，`failed` 表示没有文件通过。仅 `complete` 代表本地核验完成。查询只读上次记录，文件若曾被外部更改，请用 retry 复核。
- 退出码 0 表示命令成功，查询成功仍须读取 state。1 表示输入被拒绝。2 表示执行未完成、需复核或参数错误。Ctrl+C 返回 130。错误对象使用 `status` 和 `reason`，不打印源 URL 与原始网络异常。

## 禁网回归

在有 libseccomp 的 Linux 主机上执行。使用合成响应，含子进程在发布前后退出、并发启动、暂停、取消、磁盘不足、摘要不符和已有文件保护。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  test_local_jobs test_client_cli test_dashboard test_safe_download test_intake test_space
```
