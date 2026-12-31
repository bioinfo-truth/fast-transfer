# M1 本机磁盘和分片边界验证

覆盖 [#4](https://github.com/bioinfo-truth/fast-transfer/issues/4) 和 [#5](https://github.com/bioinfo-truth/fast-transfer/issues/5)。网络对端、账户等级、余额与对象存储均由测试夹具提供。未连接运行环境、真实账户或真实订单。中转发布包只包含中转组件，通用 Task 与百度 SDK 单独验证。

## 复现

在 Linux 上用 Python 3.14 和 libseccomp 运行。先按[官方 SDK 复用说明](../official-sdk-reuse.md)准备编码器。本轮使用已有的固定版本，摘要与 [SDK 验证记录](sdk-codec-2026-11-11.json) 一致。确认没有跳过依赖编码器的用例。

```sh
set -eu
sha256sum scratch/official-sdk-reuse-20261111/ft-sdk-codec
FT_REPORT_TEST_PEAK=1 python3 -B -m unittest discover -s tests -p 'test_ft_storage.py'
env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -S -B tests/support/run_workflow_isolated.py \
  $(ls tests/test_*.py | grep -v test_mcp_local_http.py | sed -e 's|tests/||' -e 's|\.py$||')
env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -S -B tests/support/run_local_sse.py
```

602 项禁网测试与 24 项本地回环测试通过。110 项中转测试已计入禁网结果。

## 磁盘压力与恢复

合成文件为 6 MiB 重复字节经 gzip 零压缩级别封装。每次写入完成时采集文件大小和 `st_blocks × 512`，分别取最大值。分配块数取决于文件系统。

| 采样文件 | 逻辑字节峰值 | 已分配字节峰值 |
| --- | ---: | ---: |
| 发送端单片临时文件 | 5,515,509 | 5,517,312 |
| 接收端暂存文件 | 6,291,959 | 6,295,552 |

采样仅覆盖载荷文件，未统计目录、账本、日志、文件系统元数据或其他进程。用 `/dev/full` 触发内核 ENOSPC，另行模拟同步时配额耗尽、短写、可用空间下降和检查点改名后丢失响应。未耗尽主机磁盘或内存。未验证实际文件系统写满、OOM、长期负载和云端自然过期。

首片确认后空间不足可以让其他订单先完成。恢复时保留原上传，首片只发一次。接收失败会保留已确认前缀，按版本复用已合并对象。测试时钟推进到配置的暂停期限后，替换对象触发人工核查，原对象核对通过才清理并返还峰值额度。

### 接收端中断与过期后的恢复

在临时接收目录中复现。以下命令覆盖接收端写入失败、数据回读、清理后的续传及版本切换。切换演练只使用已提交的本地 Git 版本。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  test_ft_receiver_commit test_ft_storage test_ft_expiry
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  support.rehearse_relay_release
```

- 用 `/dev/full` 只替换提交断点时的临时文件描述符，触发内核 ENOSPC。另在第二窗替换断点前注入 EDQUOT。两种情况下原断点都保留，已合并对象仍占容量，另一单可先完成。恢复后复用原对象。
- 模拟断点改名后目录同步持续失败，验证重启后即使文件可见也不得提前删除对象。另模拟发布目录同步失败，验证保留暂存链接，复核成功后只完成一次交付。
- 在接收第一窗或第二窗的首个 MiB 后中断，模拟定时清理前后重启。验证仅剩恰好够用的容量时可恢复，前缀损坏、写入意图不符、文件调换或多链接时报错并保留证据。模拟截断结果丢失，重启后从同一偏移继续。
- 用候选包的独立接收进程读取中断记录。发送端拒绝修复请求，接收端只移除未确认尾部。上述验证使用内存对象存储和模拟时间，未写满实际磁盘，未验证物理断电或云端自然过期。

## 百度上传

默认 1 GiB 单文件、4 MiB 分片、最多 1024 片。放宽单文件配置后仍检查分片数、账户、磁盘与内存。合成边界覆盖 1024 片及多 1 字节超限、20 GB 本地配置上限和异常分片序号。实际 SDK 编码器生成 1024 项哈希清单、序号 1023 的单字节尾片及合并请求。未传输数 GiB 真实数据。

内部保守策略按账号等级分别采用十进制 4 / 10 / 20 GB 单文件和 4 / 16 / 32 MB 实际分片上限。4 MiB 超过 4 MB，最低档会拒绝超过 4,000,000 字节的默认分片。没有验证平台当前权限或上限。原会话重试前也复核余额，余额不足不消耗一次重试机会。

历史真实文件报告见[小文件](../protein-pilot-2026-11-11.md)和[大文件](../mouse-pilot-2026-11-11.md)。原生元数据 MD5 可能不同，交付仍要求完整回读核验。

### 百度一次性重试与本地进度写入中断（#4、#5、#13）

在具备项目固定 SDK 编码器的本机执行以下隔离测试。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  test_task_retry test_task_upload_process test_task_recovery
```

26 项通过。使用合成网盘，在子进程收到重试确认并持久化后、更新任务进度前发送 SIGKILL。新进程连续两次[补记回执](../mvp-task-upload.md#已确认重试回执的本机补记)，远端模拟状态没有变化。恢复后首片共发送两次（原请求和一次重试），尾片、合并、完整回读各一次。若在重试结果落盘前终止进程，任务保留未知状态并转人工核查。

另注入磁盘预算拒绝，核对恢复前后的重试记录完全一致。替换会话、修改同长度源文件、变更账户或审批摘要、缺少绑定、回执错片或损坏均拒绝补记。未填满真实磁盘，未访问真实网盘，未部署。
