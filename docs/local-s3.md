# 交付到自有 S3 兼容存储

适用于已经在本机核验、获准交付到指定桶的文件。目标桶须已存在。客户端按文件处理，不创建桶，不设置 ACL，不修改桶策略，也不执行删除或回滚。桶的实际可见性和生命周期由存储方配置决定。

## 先离线检查

将下列示例中的任务目录、桶、前缀、服务地址和签名区域替换为已核实的值。也可用 `@ID` 代替目录。示例域名仅作占位。

```sh
ft=./dist/fast-transfer
"$ft" local verify ./batch
"$ft" deliver ./batch --to s3 --bucket research-files --prefix project/batch \
  --endpoint https://store.example.invalid --region region-1 --json
```

默认计划只在本地检查，不能证明远端存在、可写或支持条件写入。计划无需 Boto3 和云凭据。目标键由前缀及文件名组成，按 UTF-8 计最多 1024 字节。拒绝空路径段、点目录、父路径和反斜线。请使用[通用桶名](https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucketnamingrules.html)和[常规对象键](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html)。

- 使用兼容服务时，明确传入可信任的 HTTPS 服务地址，可以包含端口，不可包含路径前缀、用户信息、查询串或片段。客户端按路径形式构造桶名和对象键。确认服务支持条件写入和 SHA-256 请求校验。
- 使用 Amazon S3 时可省略 `--endpoint`，由 SDK 根据区域选择 AWS 服务地址。客户端忽略环境变量或配置文件中的自定义服务地址，以免目标意外变化。区域错误时先核实归属区域，不依赖写入重定向。
- 实际执行使用运行客户端的 Python 环境中的 [Boto3](https://docs.aws.amazon.com/boto3/latest/guide/quickstart.html) 和其[凭据提供器](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)。建议使用已有的受限配置或角色，执行前核对账号、桶策略和目标前缀。不要将密钥写进命令、清单或报告。客户端需能读取对象和写入新对象。Amazon S3 对缺失对象的响应还取决于 `s3:ListBucket` 权限，可能返回 403。客户端只会在明确收到对象不存在的响应后尝试写入。[GetObject 权限说明](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/get_object.html)

## 授权后执行

核对来源使用范围、对象存储容量、请求及完整读回可能产生的[服务费用](https://aws.amazon.com/s3/pricing/)后，才能在上面的交付命令中同时加上 `--apply --yes`。兼容服务的费用和权限以相应提供商为准。

```sh
"$ft" deliver ./batch --to s3 --bucket research-files --prefix project/batch \
  --endpoint https://store.example.invalid --region region-1 --apply --yes --json
```

1. 对目标键执行 GET。内容存在时逐块读取并比对长度和 SHA-256。一致则直接核验通过，不一致则保留原对象并报告冲突。
2. 明确不存在时，发送一次带 `If-None-Match: *`、长度和 SHA-256 校验值的 [PutObject](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/put_object.html)。单文件上限为 5,000,000,000 字节，暂不支持分段上传。详见 [Amazon S3 单次上传限制](https://docs.aws.amazon.com/AmazonS3/latest/userguide/upload-objects.html)。
3. 写入成功后重新 GET 全部内容。若并发写入触发 412，也只读取并核对现有对象。只有长度和 SHA-256 都吻合才报告 `verified`。ETag 和上传成功响应不足以确认完整性。兼容服务能否在并发场景中防止覆盖，取决于它是否正确实现[条件写入](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)。

## 脚本读取结果

执行时结合退出码与 `status` 判断。计划和成功交付都会退出 0。只有 `status` 为 `verified` 才代表本次核对了全部远端对象。已存在且内容一致的对象计入 `existing`，也计入 `verified`。这些数字不代表收件人已经领取。签发下载链接需另行授权，参见[临时下载链接](local-links.md)。

`ft local deliveries ./batch --json` 可查看脱敏摘要。同一任务以相同目标参数再次执行时沿用同一 `delivery_id`，每次仍会重新核实源文件和目标对象，保存最新摘要。失败或需要复核时，检查本次返回的 `files[].reason` 和 `status`。遇到 `review` 先核查远端，不要自动重试。部分交付不会回滚已写入的对象。

## 遇到异常

| 错误码 | 处理建议 |
| --- | --- |
| `s3_sdk_unavailable`、`s3_sdk_unsupported` | 检查客户端所在 Python 环境的 Boto3 和 Botocore 是否支持 `IfNoneMatch`、`ChecksumSHA256` 和禁用重试。 |
| `s3_client_unavailable`、`s3_access_denied`、`s3_read_failed` | 核对已授权的账号、区域、端点和对象读取权限。检查失败不会触发补写。 |
| `s3_single_put_limit` | 单文件超过上限，改用已验收的其他交付方式。 |
| `s3_object_conflict`、`s3_write_conflict` | 检查已有对象和其他写入者，必要时选用新前缀。 |
| `s3_write_unknown`、`s3_readback_failed`、`s3_readback_mismatch` | **目标对象可能已写入。** 先核实远端对象、版本、长度和摘要。客户端不会自动重发 PUT 或删除对象。再次明确执行时会重新检查目标。 |

## 验收范围

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_local_s3 test_deliver_cloud
```

标准回归使用假客户端和合成数据。另已在禁网环境用 Boto3 1.40.0、Botocore 1.40.76 及模拟响应检查 SDK 参数、单次条件写入与重定向防重发。没有连接真实对象存储、使用真实凭据或验证具体服务商的权限、性能和费用。
