# M2 本地清单任务

开发候选 `0.4.0-dev`。适用于 Linux 和 Python 3.10 以上版本，依赖标准库。使用受信任的本地文件系统，需要支持目录锁、原子改名和同卷硬链接。构建单文件客户端后可复制到其他目录执行。

```sh
python3 -ISB scripts/build-client.py --output ./dist/fast-transfer
./dist/fast-transfer local --help
./dist/fast-transfer local submit examples/ncbi-ecoli-protein/manifest.json -o ./batch
./dist/fast-transfer local status ./batch --json
./dist/fast-transfer local list
```

以上命令只访问本机。提交时须指定**尚不存在的目录**，父目录须已存在。使用原有公开文件清单契约，本地任务和 check 最多 5,000 个文件、清单 16 MiB，私有订单和旧 download 入口仍限定 100 个文件、1 MiB，单文件默认 1 GiB，超时默认每文件 1800 秒。提交时可设 `--max-file-bytes` 和 `--timeout`。按整批大小做空间预检，执行时继续按文件和写入进度检查。预检不锁定磁盘空间。

## 多任务与后台执行

`local list` 列出当前用户登记的任务。目录和 `@ID` 都能用于查询、运行、暂停、恢复、取消和补传。ID 使用小写十六进制，支持至少 8 位的唯一前缀。发生重名时用 `local list --json` 中的完整 `job_id`。名称以 @ 开头的相对目录请写成 `./@name`。

以下示例从已提交的任务读取 ID。仅在允许本机访问清单来源时执行 run。

```sh
ft=./dist/fast-transfer
job=$("$ft" local status ./batch --json | python3 -c 'import json,sys;print("@"+json.load(sys.stdin)["job_id"])')
"$ft" local run "$job" --background --json
"$ft" local status "$job" --watch --interval 2 --json
```

- `run`、`resume` 和 `retry` 支持 `--background`（简写 `-b`）。只有子进程取得任务执行锁并写入运行状态，启动命令才会返回 `started`。同一目录仅允许一个执行者。收到 `background_start_unknown` 应先查状态。后台进程不依赖原终端，系统重启后需手工恢复。运行环境仍可能在登出时停止用户进程。
- `local list --watch` 跟踪全部已登记的活跃任务，`local status @ID --watch` 跟踪一个任务。客户端按本地时钟轮询，默认间隔 2 秒，允许 1 至 86400 秒。首次输出快照，随后仅输出变化。查询范围内没有运行或正在停止的任务时退出。Ctrl+C 结束观察，后台进程继续运行。JSON 模式每次变化独占一行。列表的 `jobs` 数组使用汇总字段，`label` 为首个文件名。单任务查询包含逐文件详情。
- 索引位于 `$XDG_STATE_HOME/fast-transfer/local-jobs/`，默认在 `~/.local/state/` 下，记录本机路径和 ID。保留目录的原有权限保护，不要对外发布索引。提交未能登记时返回 `warning=registration_failed`，仍可使用目录操作。旧任务或移动过的任务可执行 `local register DIR` 重新登记。找不到目录、记录损坏或 ID 不匹配时显示 `unavailable`，不会转而操作占用原路径的新任务。

## 执行与控制

只在确认清单和本机直连公开 HTTPS 源的权限后执行下载。该命令独立于私有订单服务。顶层 `submit` 和 `status` 仍是私有订单命令，原有中转订单不会自动转入本地下载。

| 命令 | 作用 |
| --- | --- |
| `fast-transfer local run ./batch` | 前台执行已提交的任务，独占该目录的执行锁。 |
| `fast-transfer local status ./batch --json` | 读取一次本地记录。可由脚本轮询，不发起下载或清理。 |
| `fast-transfer local pause ./batch` | 可在另一终端请求暂停。正在等待网络响应时须等待读取返回或超时。 |
| `fast-transfer local resume ./batch` | 恢复已暂停或意外中断的任务，在前台执行。 |
| `fast-transfer local retry ./batch` | 复核部分完成、失败或已完成任务，仅下载缺失文件。 |
| `fast-transfer local cancel ./batch` | 请求终止，保留已核验文件和本地记录。取消后不能再启动此任务。交互式终端会询问，可用 --yes 确认。 |

每次恢复或补传开始时归零本轮核验计数，逐项重新核实，保留上次成功的摘要供比对。恢复粒度为文件。中途停止的文件从头下载。客户端将清单快照、设置、逐文件结果和未完成的临时文件保存在私有的 `.ft/` 下，请勿手动编辑或放入其他文件。临时文件通过长度和清单摘要校验后才发布到输出目录，不覆盖同名文件。恢复时对现有文件重新计算摘要，冲突时报告失败并保留原文件。核对冲突后可另行移走不匹配的文件再重试。

## 脚本约定

加 `--json` 时，非观察模式输出一个 JSON 结果或错误对象。任务可按目录或 ID 定位，`job_id` 是本次提交的稳定标识。快照包含 `schema_version`、`state`、`completed`、`total`、`failed`、`verified_bytes`、`total_bytes`、`active`、`current_bytes` 和 `files`。活动文件索引从 0 开始，空闲时为 null。列表中的 active_name、active_size 和 active_phase 对应正在处理的文件。中断时 active 为空，interrupted_file 和 current_bytes 保留最后的进度。当前字节数也可能来自本地复核，不能当作已核验字节或网络速度。逐文件失败原因见 `files[].reason`。

- `ready` 等待启动，`running` 正在执行。收到 `pausing` 或 `cancelling` 后继续查询，直到出现 `paused` 或 `cancelled`。执行进程消失后，`interrupted` 可用 resume，`cancel_pending` 需再次执行 cancel 确认停止。
- `partial` 表示部分通过，`failed` 表示没有文件通过。仅 `complete` 代表本地核验完成。查询只读上次记录，文件若曾被外部更改，请用 retry 复核。
- 退出码 0 表示命令成功，查询成功仍须读取 state。1 表示输入被拒绝。2 表示执行未完成、需复核或参数错误。Ctrl+C 返回 130。错误对象使用 `status` 和 `reason`，不打印源 URL 与原始网络异常。

## 禁网回归

在有 libseccomp 的 Linux 主机上执行。使用合成响应，含后台启动确认、父进程退出后的控制、短 ID 冲突、路径复用、子进程在发布前后退出、并发启动、暂停、取消、磁盘不足、摘要不符和已有文件保护。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  test_local_jobs test_client_cli test_dashboard test_safe_download test_intake test_space
```

## 本地批量回归

在 Linux 测试机执行以下无网络测试。它用 1,000 个 12 字节合成文件演练请求、落盘、校验和恢复。首轮故意返回 5 个错误内容，检查有 995 个文件通过。第一轮 retry 应仅请求失败的 5 个文件，第二轮 retry 只做本地复核，网络请求数为 0。测试替代了网络响应和磁盘余量探测，结果仅反映当前文件系统上的处理开销。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py local_batch_acceptance
```
