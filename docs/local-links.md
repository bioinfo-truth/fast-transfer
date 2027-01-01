# 为已有 S3 对象签发临时下载链接

适用于本人有权读取并向指定收件人提供的对象。先确认文件可再分发、目标存储账号和域名可信、收件人范围明确。签发会完整读取远端对象，可能产生请求和流量费用。工具不会上传、修改或删除对象，也不会把链接发送给任何人。若对象尚未存在，请先单独完成 [S3 交付](local-s3.md)。

**拿到链接的人可能在有效期内反复下载文件。** 私有输出文件、查询串和包含链接的截图都应按凭据保管，不要提交到仓库、公开日志、工单或聊天记录。不要开启会打印 HTTP 请求详情的 SDK 调试日志。[Amazon S3 预签名 URL 使用与权限说明](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html)

## 先做离线计划

将命令中的任务目录、桶、前缀、签名区域和服务地址换成已经核实的值。也可使用 `@ID` 代替目录。示例中的域名是占位符。输出位置选择任务目录和任何 `.ft` 目录以外、本机私有目录中的新文件。

```sh
ft=./dist/fast-transfer
umask 077
private_dir="$(mktemp -d)"
"$ft" deliver ./batch --to link --bucket research-files --prefix project/batch \
  --endpoint https://store.example.org --region region-1 --ttl 3600 \
  --links-out "$private_dir/links.json" --json
```

默认计划只做本地检查。它不会签发链接或验证云端权限。服务地址必须显式提供，使用 HTTPS 公共域名，可带端口，不含路径前缀、用户信息、查询串或片段。直接 IP、单标签主机名及本地域名均不可用。执行前检查 DNS 结果是否均为公网地址。实际 TLS 连接由 SDK 建立，DNS 预检不会锁定后续解析结果，请只使用受信任的服务地址。

## 授权后签发

确认计划、对象存储账号和接收范围后，在同一命令中添加 `--apply --yes`。客户端使用 [Boto3 的凭据配置](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)，不通过命令行传入密钥。执行需要在运行客户端的 Python 环境中安装 Boto3。

1. 每个对象都先执行 GET，按块核对实际字节数和 SHA-256。远端不存在、无法读取或与本次本地复验结果不一致时，不为该对象签名。
2. 如果读回包含具体版本号，签名会限定到该版本。签发账号还需具有对应版本的读取权限。无版本号或版本号为 `null` 时，链接指向对象键。**在这种情况下，请保证链接有效期内不复用该键，否则收件人可能读到变更后的内容。** [GetObject 版本权限](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/get_object.html)
3. 只使用 SDK 的 [GET 预签名接口](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/generate_presigned_url.html)，检查返回的 HTTPS 地址、域名与端口、桶、键、版本及签名时长。当前要求服务支持路径形式的对象地址和 Signature V4。签发成功表示生成了下载链接，不能据此认定收件人已经领取。
4. `--ttl` 以秒为单位，默认 86400，范围 1 至 604800。每条链接的 `expires_at` 是按签名时间和请求时长计算的 UTC 名义到期时间。**临时凭据、角色会话、权限变更或存储策略可能使链接提前失效。** 选择足够完成下载的最短时长。[AWS 有效期说明](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html#PresignedUrl-Expiration)

## 读取结果

执行命令返回 0 且 `status` 为 `links_issued` 时，才可按 `links_written` 确认已写入的条数。只有 `--links-out` 指定的新文件含有 URL，权限为 `0600`。该 JSON 的 `schema_version` 为 1，`files` 数组中每项有 `name`、`size`、`sha256`、`url`、`expires_at` 和 `version_bound`。交付前核对每一条的到期时间和版本绑定情况。若 `version_bound` 为 `false`，存储管理员需确保该键的内容保持不变。

`ft local deliveries ./batch --json` 仅显示汇总信息。签名和版本号不会出现在普通回执中。只要有一个对象未通过核验或签名失败，就不会发布部分链接文件。此时即使有单个文件已标记 `issued`，`links_written` 也为 0。处理原因后需重新明确授权，重新签发不会让早先发出的链接失效。

## 故障处理

| 错误码 | 排查方向 |
| --- | --- |
| `links_output_and_endpoint_required`、`invalid_link_endpoint`、`invalid_s3_endpoint` | 同时提供 `--links-out` 和 `--endpoint`，核对 HTTPS 服务地址和公共域名。 |
| `report_output_exists`、`report_output_conflict` | 选择任务目录及所有 `.ft` 目录外的私有新文件，禁止覆盖已有文件。 |
| `links_output_unknown` | 写入或同步未能确认，先检查指定位置是否存在文件、权限及内容。不要盲目重发或将文件输出到终端。 |
| `link_expired_before_publication` | 至少一条链接在写文件前已经到期，整批不写出。减少每批对象数，或适当增加时长后重新授权。 |
| `invalid_link_ttl` | 传入 1 至 604800 的整数秒数。 |
| `nonpublic_dns_result`、`dns_lookup_failed` | 核实服务域名和公开 DNS 解析。 |
| `link_object_unavailable`、`link_object_mismatch` | 核对账号、区域、键、对象版本、权限以及本地复核结果。不要直接覆盖现有对象。 |
| `link_signing_failed`、`invalid_signed_link` | 核对 SDK、临时凭据、系统时间、签名区域和路径式地址兼容性。不要在排障材料中附上生成的链接。 |

删除本地文件不会使已发出的链接失效。若链接泄露，请立即联系存储管理员处理访问权限，并核查存储方的访问记录。

## 离线回归

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py \
  test_local_links test_local_s3 test_deliver_cloud
```

回归使用合成对象，检查错误脱敏、拒绝非公开端点、对象差异、错误时长、版本绑定和只读调用。另在禁网环境以纯合成身份和 Botocore Stubber 验证 Boto3 的签名输出。未使用真实凭据、访问云存储或验证实际下载、吞吐量及服务商可用性。
