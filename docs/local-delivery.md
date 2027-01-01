# 交付已核验的本地任务

`ft deliver` 会先检查参数和指定目录。默认只给出计划，不读取凭据、不提交订单或建立远程连接。交互终端加 `--apply` 后按提示确认，脚本在核对权限、目标和费用后同时传入 `--apply --yes`。单独的 `--yes` 不执行写入。

```sh
./ft local verify ./batch
./ft deliver ./batch --to local --directory "$EXISTING_PRIVATE_DIR"
./ft deliver ./batch --to local --directory "$EXISTING_PRIVATE_DIR" --apply --yes
./ft local deliveries ./batch --json
```

`batch` 可替换为 `@ID`。实际交付要求任务已完成并重新核对所有文件的长度、摘要和原始收据。源文件发生变化会中止。不要把用于交付的文件夹设为来源任务目录。客户端没有常驻后台交付队列，需要保持本次命令运行。

| 目的地 | 参数 | 核验与限制 |
| --- | --- | --- |
| [本地目录](local-copy.md) | `--to local --directory ABSOLUTE_DIR` | 已有的私有目录，目标复读 SHA-256，同名不同内容不覆盖 |
| [NAS](local-copy.md) | `--to nas --mount MOUNT --directory ABSOLUTE_DIR` | 要求真实挂载点，绑定整批的挂载与目录身份 |
| [远程 Linux](local-ssh.md) | `--to ssh --host ALIAS --directory project/batch` | 已配置的 SSH 别名，路径相对于远程家目录，核对远端回执 |
| [自有对象存储](local-s3.md) | `--to s3 --bucket NAME --prefix PREFIX` | 可选 boto3，条件写入后读回，单对象不超过 5,000,000,000 字节 |
| [临时链接](local-links.md) | `--to link --bucket NAME --prefix PREFIX --endpoint ORIGIN --links-out NEW_FILE` | 先对自有存储已有对象读回核验。默认请求 86,400 秒，有效期可能受凭据限制。签名仅存入新私有文件 |
| 运营方百度网盘 | `--to baidu --api ORIGIN --token-file FILE` | 显式配置运营方，按原 v1 订单提交已审核来源，排队不代表已交付 |

`--to cloud` 只在已授权运营方配置可用时选择百度网盘。它不会自动改用临时链接。该路径要求可再分发的已审核 v1 清单，并由运营方按清单取源。限制 50 个文件，支持指定 `--order`，未指定时使用任务标识派生的固定订单号。可以使用 `FAST_TRANSFER_API` 和 `FAST_TRANSFER_TOKEN_FILE`。若提交结果不明，查 `ft status ORDER_ID`，保留原订单号核对，客户端不会自动重复提交。运营方的网盘核验、分享、领取、保留与中转清理由已有服务分别记录。客户端不会把本地 v2 清单直接提交给运营方。

## 判断结果

`planned` 表示离线检查通过。实际执行会将不含路径、签名和凭据的状态保存在私有任务元数据中。目标验证通过的文件计入 `verified`，其中 `existing` 是再次核对时已在目标存在的数量。发生冲突可保留原件并处理其余文件。出现写入结果不明、挂载身份变化等情况时暂停该批后续写入，返回 `review`。异常退出后列表保留最近保存的阶段，需核对目标结果。生成链接、进入运营方队列、用户领取是不同事件。

开发验收使用临时目录、模拟 SSH、模拟挂载变化和禁网 SDK 测试。真实 NAS、SSH 主机、S3 兼容服务和百度网盘上的本版行为均需授权后实测。当前版本不会为临时链接自动建立、延期或清除 R2 副本。
