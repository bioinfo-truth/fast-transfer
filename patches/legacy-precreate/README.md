# 旧版整文件服务的百度预创建失败清理

适用于 [#10](https://github.com/bioinfo-truth/fast-transfer/issues/10) 中已写完 R2、尚未上传百度分片的订单。新版切片中转在接收确认后独立回收，常规包和操作员包均不安装本补丁。旧服务完整源码另行保管。本目录只提供差异、清理模块的引用、兼容性检查和测试。

## 清理边界

- 只认百度预创建请求自身返回的完整 HTTP 200 JSON、整数 `errno=20016` 和唯一匹配的失败记录。目录操作失败、其他错误码、重复字段、矛盾的成功字段、网络超时和旧版含糊的错误记录均不授予删除权限。
- 在执行锁内先持久化清理意图，确认写入进程停止。按任务绑定、文件序号、对象键、大小、完成回执、ETag 和预创建意图核对归属。HEAD 返回后在队列锁内再次核对订单、暂停状态、预取和操作记录，仅允许带原 ETag 的条件删除。底层不支持条件删除时停止，禁止降级。
- 删除响应丢失后保留占用。重启时重新检查对象，同键新版本受到保护。只有同键 HEAD 确认 404 后，才在同一事务中记录清理回执、释放容量并将订单置为 `held`。交付标志保持 `false`，原预创建意图保留以便审计。
- 如果原结果不明，最多核对已经消失的对象。旧的无方法标识清理意图也不能触发删除。版本指纹变更、活跃预取或状态不一致时暂停核查。升级前应先核对在途任务，禁止直接改写旧日志或把存量未知操作视为拒绝。
- 未完成的分片上传、定时回收和生命周期验证由[中转运维流程](../../docs/relay-operations.md)另行处理。

## 当前服务器离线复现

在仓库根目录运行公开测试。需要 Linux、Python 3.11+ 和 libseccomp。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_legacy_precreate
```

有匹配的旧版源码时，可将 `LEGACY_SOURCE` 指向仅含代码的本地副本。以下命令还需要 Git。仅在全新临时目录构建和验证，保留原始目录。请勿将生成的旧代码或配置发布到公开仓库。

```sh
set -eu
work=$(mktemp -d)
python3 -ISB patches/legacy-precreate/stage.py "${LEGACY_SOURCE:?}" "$work/overlay"
mkdir "$work/verify"
cp -R "$LEGACY_SOURCE/fast_transfer" "$LEGACY_SOURCE/experiments" "$LEGACY_SOURCE/tests" "$work/verify/"
cp -R "$work/overlay/." "$work/verify/"
(
  cd "$work/verify"
  env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_r2_precreate_cleanup
)
```

`revisions.json` 固定五个基础文件的 SHA-256。已有补丁的版本还需匹配原清理模块及测试。工具按 `base`、`v1` 或 `v2` 识别输入，在临时副本上依次应用所需差异，核对七个输出文件的哈希和 Python 语法后写入新目录。请勿单独应用零上下文差异。输出只含七个覆盖文件，仍需配套旧版服务及其依赖。

本机用三个基线副本生成的七个文件逐字节一致。混合版本和已存在的输出目录均被拒绝。旧服务代码副本通过 144 项禁网测试（含 12 项专项测试）及 2 项本机回环测试。公开测试另有 9 项。全部使用合成输入，尚未部署或验证真实云端删除、自然到期和账户用量。
