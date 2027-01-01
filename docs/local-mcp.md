# 用 MCP 查询和管理本地任务

已有支持 stdio 的 AI 客户端时，让它启动 `fast-transfer mcp`。默认只能查看当前用户已登记的任务。服务本身不监听端口，不需要 API 密钥。仅开启 `--allow-download` 后，指定任务的后台执行进程才可能直连其清单中的公开 HTTPS 来源。

## 先接入一个任务

1. 按[本地任务说明](local-jobs.md)创建任务。在终端运行 `fast-transfer local list --json`，从 `jobs[].job_id` 复制完整的 64 位小写十六进制 ID。
2. 在 AI 客户端中添加 stdio 服务。以下示例适用于使用 `mcpServers` 的客户端。将命令改为本机可执行文件的绝对路径，将 `FULL_ID` 换为上一步的值。

```json
{
  "mcpServers": {
    "fast-transfer": {
      "command": "/absolute/path/to/fast-transfer",
      "args": ["mcp", "--job", "FULL_ID"]
    }
  }
}
```

3. 重新连接服务，确认工具列表中只有 `local_list` 和 `local_status`。可以让助手“列出可见任务，汇报已核验字节和失败文件序号，不启动任务”。
4. 如需允许多个任务，重复附加 `"--job", "FULL_ID"`。去掉全部 `--job` 后，两个只读工具可见本用户的**全部登记任务**，包括随后登记的任务。

AI 客户端应当与提交任务时使用相同的 Linux 用户和任务索引。若提交时设置了 `XDG_STATE_HOME`，也要在客户端传入相同的绝对路径。默认索引位于 `$HOME/.local/state/fast-transfer/local-jobs`。列表为空时，先在相同环境检查 `local list --json`。移动过的目录可用 `local register DIR` 重新登记。请勿把索引、配置或任务 ID 发布到公共渠道。

在终端直接运行 `fast-transfer mcp` 会安静等待标准输入。下面的离线检查仅列出工具，读到文件结尾后自动退出。

```sh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}' | fast-transfer mcp
```

## 授权和结果

| 启动选项 | 工具 | 行为 |
| --- | --- | --- |
| 默认 | `local_list` | 按 ID 排序，每页最多 25 项。返回 `next_after` 时，把该值传给下次的 `after`。 |
| 默认 | `local_status` | 读取任务记录。文件序号从 0 开始，每页最多 100 项。把 `next_offset` 传给下次的 `offset`。可设 `failed_only: true` 仅查看失败项，汇总仍代表全批。 |
| `--allow-verify` | `local_verify` | 离线重算文件摘要，保留原任务状态。返回本次 `state`、`recorded_state`、汇总及前 100 项失败记录。出现 `truncated: true` 时可用本机[复核报告](local-report.md)查看全部。 |
| `--allow-control` | `local_pause`、`local_cancel` | 请求暂停或永久取消。取消保留已核验文件，任务无法再启动。 |
| `--allow-download` | `local_run`、`local_resume`、`local_retry` | 按原清单在后台启动、恢复或复核补传。可能产生网络和存储开销。 |

每个 `--allow-*` 开关都独立生效，都要求启动参数中至少有一个 `--job`。例如只允许单个任务离线复核，把示例的 `args` 改为 `["mcp", "--job", "FULL_ID", "--allow-verify"]`。所有附加工具都要求 `job_id` 和布尔值 `confirm: true`。启动时的授权范围决定可调用的工具和任务。客户端应在调用前让用户确认任务、操作及潜在费用，模型生成的布尔值无法证明用户已同意。

除列表外，每个调用都使用裸的完整 `job_id`。启动选项 `--job` 可以有前缀 `@`，工具参数不能带 `@`。服务不提供创建任务、传入路径、替换来源、执行任意命令或读取原始文件的工具。响应只包含任务标识、计数、进度、文件序号、大小、阶段和受限的错误码。文件名、目录、摘要、来源 URL 与凭证不会进入工具结果。可从本机 CLI 单独核对文件名和目录。

- 先看 `result.isError`。为兼容不同客户端，`structuredContent` 与 `content[0].text` 中的 JSON 表示同一份数据。工具执行错误返回 `isError: true` 和 `reason`，例如 `invalid_job_id`、`job_unavailable`、`confirmation_required`、`job_busy` 或 `invalid_job_transition`。未授权 ID 和失效 ID 对调用者均表现为不可用。
- 查询成功仍要检查 `state`。`started` 表示后台已启动。收到 `pausing`、`cancelling` 或 `background_start_unknown` 时先查状态。只有 `complete` 表示该次全批核验通过。文件可能被外部修改时，用 `local_verify` 或本机 `local verify` 复核。
- 进程按顺序处理请求。离线复核会读完整批文件，可能耗时。关闭标准输入即可在当前调用结束后退出服务。关闭客户端或发送 `notifications/cancelled` 不会撤销已执行的操作，也不会停止独立的后台任务。

## 协议和离线验收

采用 [MCP stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio) 和 [JSON-RPC 工具接口](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)。每条请求为一行 UTF-8 JSON，含换行最多 64 KiB。标准输出只写协议响应。通知无需响应。无效 JSON 返回 `-32700`，格式错误返回 `-32600`，未知方法返回 `-32601`，未知工具或无效请求参数返回 `-32602`。未启用的工具也按未知工具处理。

- [2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning) 每次请求都携带版本和客户端能力。可先发 [`server/discover`](https://modelcontextprotocol.io/specification/2026-07-28/server/discover)，也可直接调用 `tools/list` 或 `tools/call`。版本不支持时返回 `-32022` 和支持列表。
- [2025-11-25 和 2025-06-18](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) 采用 `initialize`、`notifications/initialized` 握手，支持 `ping`。两种协议方式都只声明工具能力。

在仓库根目录运行以下命令可构建临时客户端，用隔离的 HOME、索引和合成文件验证 stdio 双向通信、权限、错误恢复、离线复核与后台操作。测试需要 Linux、Python 3.10 以上版本和 libseccomp。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_local_mcp
```
