# fast-transfer 单文件客户端

当前为本地开发候选，代码和安装包尚未公开发布。目标是在 Linux 上复制一个文件即可看进度、核对清单或下载公开数据。已有[订单服务](https://github.com/bioinfo-truth/fast-transfer/wiki/R2-Multi-Order)的操作方也可用同一客户端提交和查询订单。客户端包不包含队列服务、云端执行器或凭据。

## 离线试用与部署

在包含客户端的源码目录执行下列命令。构建脚本只打包明确列出的模块，输出文件的 SHA-256，重复构建会替换同名产物。

```sh
python3 -I -B scripts/build-client.py
./dist/fast-transfer demo
./dist/fast-transfer doctor .
./dist/fast-transfer check examples/ncbi-ecoli-protein/manifest.json
```

目标机器需要 Linux 和 Python 3.10 以上版本（含 3.10），无需 pip 或 Go。复制 `dist/fast-transfer`，对照构建输出核对 `sha256sum fast-transfer`，必要时运行 `chmod +x fast-transfer`。直接运行 `./fast-transfer` 即可查看入口。清单另行提供。

- `demo` 仅用合成数据演示 R2 与百度两个阶段的已确认分片计数。
- `doctor DIR` 检查本地 Python、TLS 信任库配置以及现有目录和系统盘的空间底线。证书目录可能按需加载。实际连接、整批空间和账号权限需要分别验证。
- `check MANIFEST` 按[输入契约](https://github.com/bioinfo-truth/fast-transfer/wiki/MVP-Scope-and-Input)检查清单。输入通过后仍需审核来源与使用范围，服务端也会独立检查容量和策略。

## 公开源下载到本机

```sh
./fast-transfer download manifest.json -o ./new-batch
```

这一步会访问外网。目标目录必须尚不存在，父目录必须存在。默认单文件上限 1 GiB、每文件 1800 秒，可用 `--max-file-bytes` 和 `--timeout` 调整。按整批保留文件计算磁盘预算，保留 5 GiB 底线与 256 MiB 余量。顺序下载时显示当前文件的字节进度与平均速度，按清单核验长度和摘要，在目标目录的 `.receipts/` 下保存逐文件收据。中途失败保留已完成文件，当前版本不提供本地字节级续传。

## 已部署订单服务的操作方

只向已核实的私有服务提交获准订单。配置 `FAST_TRANSFER_API` 为 HTTPS 服务根地址，或使用默认的本机回环端口 8765。将 `FAST_TRANSFER_TOKEN_FILE` 指向本人所有、权限 0600 的 API 令牌文件。也可以逐次指定 `--api` 和 `--token-file`。令牌内容不进入命令行。

```sh
./fast-transfer submit ORDER_ID manifest.json
./fast-transfer status ORDER_ID --watch
./fast-transfer status ORDER_ID --json
```

- `submit` 调用 `PUT /v1/orders/ORDER_ID`。入队可能触发常驻执行器。同一 ID 和相同输入复用订单，内容冲突会拒绝。超时后先按原 ID 查询，避免重复下单。
- `status` 调用相同路径的 GET。加 `--watch` 后每 3 秒查询一次，仅显示变化。暂停、挂起、传输完成或进入交接时停止刷新。Ctrl+C 只结束观察。文件完成比例按文件数计算，面板另列活跃文件的已确认分片和当前预约容量。传输完成、NAS 核验和收件人确认分开记录。
- `--json` 每次更新输出一行 JSON。`--no-color`、`NO_COLOR` 或重定向会关闭动态渲染。退出码 0 表示命令成功，1 表示拒绝，2 表示需复核、订单挂起或命令参数错误，130 表示用户中断。

## 验证范围

Linux 上 Python 3.11 至 3.14 均通过 66 项客户端、清单、下载和空间禁网检查。Python 3.14 加入任务和恢复回归后共 92 项通过。测试使用合成下载响应。另在本机回环地址使用临时队列、临时令牌与实际订单 API，验证首次和重复提交、状态查询、同 ID 冲突、订单缺失和认证失败。未启动云端执行器，未验证生产部署、真实公网下载或 TB 级交付。后续验收沿用 [Issue #4](https://github.com/bioinfo-truth/fast-transfer/issues/4) 和 [Issue #7](https://github.com/bioinfo-truth/fast-transfer/issues/7)。
