# M1 验收索引

本页区分当前开发机可复现的证据、历史记录和运行端待验证项。以 [M1](https://github.com/bioinfo-truth/fast-transfer/milestone/2) 的六个 Issue 为准。发布包通过测试后仍需评审和部署。

## 如何复验

按[构建说明](../relay-operations.md#从指定提交重建)准备完整 Git 历史和隔离运行环境。另需[固定 SDK 编码器及许可证](../official-sdk-reuse.md)和已安装 boto3 依赖的独立目录。设置 SDK_LICENSE、SDK_DIR 后，在指定提交的干净检出中执行以下命令。

```sh
set -eu
out="$(mktemp -d)/artifacts"
python3 -ISB scripts/check-m1-release.py --full --window-study \
  --storage-sdk-dir "$SDK_DIR" --task-sdk-license "$SDK_LICENSE" "$out"
(cd "$out" && sha256sum --check SHA256SUMS)
```

核对 verification.json 中的 revision、三个包的摘要和各组结果。解包后复测和源码回归有重叠，分组计数。4 GiB 完整字节实验单独按[磁盘及分片验证](m1-storage-integrity.md)运行。所有网络对端均为本机回环或模拟服务。

## [#10](https://github.com/bioinfo-truth/fast-transfer/issues/10) 下游失败与回收

1. 清理器、定时器和[生命周期核查步骤](../relay-operations.md#云端生命周期核查)已在候选分支登记。旧整文件服务使用[单独的兼容补丁](../../patches/legacy-precreate/README.md)，仅在有明确拒绝证据且对象版本一致时授权删除。私有服务的现场版本仍需核对。
2. [跨包测试](../../tests/support/rehearse_downstream_failure.py)使用解包后的中转和 Task 模块，夹具把已发布的本地文件送入 Task。模拟百度预创建返回 HTTP 200 和整数 errno 20016。正常路径在预创建前已释放窗口。另一条路径丢失接收回执，模拟一小时后仍保留对象，超过 24 小时再清理，复用已校验断点且不重复传片。两条都要求另一订单能完成，重复清理后本地文件仍在，重开 Task 仍未交付，未知操作阻止自动重发。检查 task.downstream_failure 为 2。此处没有运行私有调度器。
3. 禁网回归中的 test_ft_expiry、test_ft_cleanup、test_ft_inventory、test_ft_abort_recovery 和模拟 SDK 演练覆盖锁、过期、上传编号、响应丢失和归属冲突。[真实自然到期](../relay-operations.md#自然到期的两轮只读核查)仍待验证，须同时证明完整对象消失、未完成上传终止和前缀外对照保留。模拟时钟或响应头均无法证明这一项。

## [#12](https://github.com/bioinfo-truth/fast-transfer/issues/12) 断流与队列

| 验收点 | 开发机证据 |
| --- | --- |
| 分类、退避、禁止直连 | [回环 HTTPS](../../tests/support/local_relay_https.py)覆盖拒绝连接、短响应、权限错误、限流和版本冲突。[源站故障复验](../relay-operations.md#探测成功后源站不可用)覆盖 DNS、路由和 HTML 错误页。test_ft_retry_budget、test_ft_relay_status、test_ft_url 覆盖预算、占用和路由。 |
| 原上传恢复与让出名额 | test_01_refused_then_short_body_then_recovery 检查断流后另一订单推进和原上传续传。test_ft_park_recovery、test_ft_recovery 检查占用、重入及结果未知时的保护。 |
| 重启、幂等、完整性 | test_ft_relay_delivery、test_ft_receiver_commit、test_ft_window_recovery 核对窗口和文件回执、长度、SHA-256、可用时的 MD5 和 gzip。 |
| 窗口和候选来源 | [八组窗口实验](m1-relay-window-study.json)和[渠道评估](../relay-operations.md#获取渠道与窗口评估)用于分析重传代价。Globus、Aspera 未启用。没有验证实际 ENA 线路、替代渠道授权或跨来源字节一致性。 |

## 其余集成条件

| Issue | 可复验证据 | 仍需区分的边界 |
| --- | --- | --- |
| [#11](https://github.com/bioinfo-truth/fast-transfer/issues/11) | test_ft_account、test_ft_snapshot_refresh、test_ft_pool、test_ft_url、test_ft_dynamic 验证两项目清单隔离、预占与幂等、账期和余量、状态查询、旧单保护与禁止直连。 | 模拟快照无法证明真实账户余量。现场需核实账期、其他预留和授权。 |
| [#4](https://github.com/bioinfo-truth/fast-transfer/issues/4) | [空间压力、保留底线和恢复](m1-storage-integrity.md)，以及 test_task_worker 的单工作进程保护。 | 采样峰值无法保证硬资源隔离。长期运行和系统级资源耗尽仍有风险。 |
| [#5](https://github.com/bioinfo-truth/fast-transfer/issues/5) | [分片边界记录](m1-task-boundary-study.json)、test_task_upload_process 和 test_task_readback。另有历史[小文件](../protein-pilot-2026-11-11.md)和[双文件](../mouse-pilot-2026-11-11.md)真实回读证据。 | 合成大文件没有验证当前真实账号上限。历史实测只适用于记录中的版本和文件。 |
| [#13](https://github.com/bioinfo-truth/fast-transfer/issues/13) | [解包、切换和回滚演练](../../tests/support/rehearse_relay_release.py)检查保留状态、版本兼容和拒绝不安全切换。 | 尚待现场逐项核对运行文件、外部适配器、各节点依赖与授权，在批准的部署窗口内切换并验收。 |
