# fast-transfer 单文件客户端

[开发候选 #24](https://github.com/bioinfo-truth/fast-transfer/pull/24) 已提供 Linux x86_64 和 ARM64 原生单文件构建，以及 Linux Python 3.10+ 可用的 zipapp。当前为 `0.5.0-dev`，尚未正式发布。客户端不包含订单服务、云端执行器或凭据。已有[订单服务](https://github.com/bioinfo-truth/fast-transfer/wiki/R2-Multi-Order)的操作方仍可提交和查询订单。

## 第一次试用

有受信任的原生文件时可直接从 `./ft demo --local` 开始。用源码构建时，先检出[候选提交 08d4452](https://github.com/bioinfo-truth/fast-transfer/tree/08d44520568fe0f5a1afa2aad15ab68bf89d29af)，在仓库根目录操作。请选择尚不存在的输出名和练习目录。

```sh
python3 -ISB scripts/build-client.py --output ./ft
./ft demo --local
./ft demo --local -o practice
./ft label practice "练习 01"
./ft jobs
./ft board --once
./ft verify practice --problems-only
```

第一条练习核验两份合成文本，共 11 字节，结束自动清理。第二条练习会保留任务。从 `jobs` 取带 `@` 的短 ID，用 `./ft status @ID --watch` 持续查看，脚本可读取 `--json`。`report` 查看已有记录，`verify` 重新读取磁盘，两者都可用 `--problems-only` 缩小范围。

- **交互界面**　在终端执行 `./ft board` 或 `./ft web`。浏览器会话默认只读，访问链接仅供本人使用。非交互启动时用 `--session-file` 指向新文件。见[本机 Web 控制台](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/local-web.md)。
- **下载与交付**　用 `plan` 核对来源，`get` 创建本地任务，`deliver` 先预览目的地。见[来源计划](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/source-plans.md)、[断点与镜像](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/local-ranges.md)和[交付方式](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/local-delivery.md)。
- **部署**　参见[离线包](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/client-bundle.md)、[单机安装与回滚](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/install-client.md)、[SSH 部署](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/deploy-client.md)和[Compose](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/deploy/client/README.md)。ARM64 目前有虚拟机证据。原生包未内置 boto3，可选的隔离转换需另备 Python 环境与工具。
- **自动化**　[本地 MCP 服务](https://github.com/bioinfo-truth/fast-transfer/blob/08d44520568fe0f5a1afa2aad15ab68bf89d29af/docs/local-mcp.md)默认只读。需要执行操作时限定任务与能力并逐次确认。标准输出保留给协议响应。

[路线图和验收状态](https://github.com/bioinfo-truth/fast-transfer/wiki/Roadmap)列出已验证组合及缺口。以下段落保留早期分支的用法与当时的验收记录。

## M2 本地清单任务

[开发候选 #22](https://github.com/bioinfo-truth/fast-transfer/pull/22) 在 v0.2 原型上增加 `local` 命令。使用独立的本地目录管理每个任务。需要 Linux 与 Python 3.10 以上版本。下列命令从该分支构建，在新目录离线提交和查询，无需 API 或令牌。

```sh
python3 -ISB scripts/build-client.py --output ./dist/fast-transfer-m2
./dist/fast-transfer-m2 local submit examples/ncbi-ecoli-protein/manifest.json -o ./batch
./dist/fast-transfer-m2 local status ./batch --json
./dist/fast-transfer-m2 local list
```

- 确认允许本机访问清单中的公开 HTTPS 来源后，运行 `./dist/fast-transfer-m2 local run ./batch`。顶层 `submit` 和 `status` 仍用于私有订单。既有中转订单不会自动回退到本机直连。
- 在另一终端用 `local pause ./batch` 或 `local cancel ./batch` 请求停止。等待检查点确认。取消后保留已核验文件，任务不能重启。
- 用 `local resume ./batch` 恢复暂停或进程中断的任务。用 `local retry ./batch` 补齐缺项。按文件复核，未完成文件从头下载，同名内容冲突时保留原文件并报告失败。
- 脚本可按需调用 `local status ./batch --json`。只读一次本地记录。退出码 0 表示查询成功，只有 `state=complete` 才表示本地核验已完成。详见[命令、状态和测试](https://github.com/bioinfo-truth/fast-transfer/blob/79e4b0ada76967ea91b4bd4e6442b4f6a0448e00/docs/local-jobs.md)。

### 多任务和后台执行

- `local list` 显示当前用户登记的任务。提交成功后可用目录或 `@ID`，例如 `local status @1234abcd`。ID 支持至少 8 位的唯一前缀。旧任务或已移动的任务可用 `local register DIR` 重新登记。目录被其他任务复用时，旧 ID 无法控制新任务。
- `local run ./batch --background` 在后台启动。resume 和 retry 同样支持 `-b`。返回 `started` 表示子进程已取得执行锁并写入运行状态。执行是否完成请看 status。后台执行不提供开机自启。
- `local list --watch --json` 跟踪全部已登记的活跃任务，`local status ./batch --watch --json` 跟踪单个任务。默认每 2 秒本地轮询一次，`--interval` 可调整秒数。首次输出后只在状态变化时输出，范围内没有活跃任务时退出。Ctrl+C 结束观察，后台任务继续。

开发服务器通过 93 项专项测试，含后台启动命令退出后暂停和恢复、目录复用保护、发布前后进程退出与失败补传。使用合成来源，未实测公网下载或生产部署。

## Python 版离线试用与部署

在包含客户端的源码目录执行下列命令。构建脚本只打包明确列出的模块，输出文件的 SHA-256，重复构建会替换同名产物。

```sh
python3 -I -B scripts/build-client.py
./dist/fast-transfer tui --demo
./dist/fast-transfer doctor .
./dist/fast-transfer check examples/ncbi-ecoli-protein/manifest.json
```

目标机器需要 Linux 和 Python 3.10 以上版本（含 3.10），无需 pip 或 Go。复制 `dist/fast-transfer`，对照构建输出核对 `sha256sum fast-transfer`，必要时运行 `chmod +x fast-transfer`。直接运行 `./fast-transfer` 即可查看入口。清单另行提供。

- `demo` 仅用合成数据演示 R2 与百度两个阶段的已确认分片计数。
- `doctor DIR` 检查本地 Python、TLS 信任库配置以及现有目录和系统盘的空间底线。证书目录可能按需加载。实际连接、整批空间和账号权限需要分别验证。
- `check MANIFEST` 按[输入契约](https://github.com/bioinfo-truth/fast-transfer/wiki/MVP-Scope-and-Input)检查清单。输入通过后仍需审核来源与使用范围，服务端也会独立检查容量和策略。

## 全屏面板（0.2.0 本地候选）

交互界面使用 Python 标准库 curses，窗口至少 64 列、19 行。可用以下三种方式启动。

| 用途 | 命令 |
| --- | --- |
| 离线演练，含合成历史曲线 | `fast-transfer tui --demo` |
| 通过下文的私有 API 只读监控指定订单 | `fast-transfer tui ORDER_A ORDER_B` |
| 在服务机查看和控制现有队列 | `fast-transfer tui --service /path/to/xtransfer --state /path/to/state` |

服务机模式只应指定已核实的本地 `xtransfer` Python 启动脚本及对应私有状态目录。客户端使用当前 Python 运行该脚本的 `status`、`pause` 和 `resume` 子命令，可追加订单号筛选。队列服务需另行部署。远程模式每轮最多同时查询 4 个订单，仅使用 GET。正常刷新间隔约 3 秒。加 `--once` 或重定向输出可取一次快照，`--json` 返回单个对象。

- 上下键或 `j/k` 选择订单，`[` 和 `]` 浏览文件，`g` 刷新并跟随当前文件，`q` 退出面板。退出不停止任务。
- 在服务机或演示中按 `p` 暂停 ready 订单，按 `r` 恢复 paused 订单。核对完整订单号后在 15 秒内按 `y` 确认，其他键取消。暂停在服务端检查点生效。控制结果不明时先查看状态，客户端不重发控制命令。
- 文件进度按数量计算。R2 和百度两条曲线分别显示相邻采样之间新增确认分片数除以经过秒数，各自按窗口内峰值缩放。接口未提供每片实际字节数，因此不换算成 MB/s。
- ETA 按最近最多 8 次文件完成记录的平均间隔和剩余文件数估算。至少要观察到两次完成进度变化。暂停、计数回退、刷新失败或长时间没有新样本时清除估计。文件大小差异或排队可能影响准确度，结果仅供参考。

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
- `--json` 每次更新输出一行 JSON。`--no-color`、`NO_COLOR` 或重定向会关闭普通命令的动态渲染。全屏模式下禁用颜色仍可交互。退出码 0 表示命令成功，1 表示拒绝，2 表示需复核、订单挂起或命令参数错误，130 表示用户中断。

## 0.2.0 验证范围

0.2.0 在 Linux 的 Python 3.11 至 3.14 均通过 76 项客户端、清单、下载和空间禁网检查。Python 3.14 加入任务和恢复回归后共 249 项通过。测试使用合成下载响应。另在本机回环地址使用临时队列、临时令牌与实际订单 API，验证首次和重复提交、状态查询、同 ID 冲突、订单缺失和认证失败。全屏面板在临时双订单队列中验证了取消确认、暂停、恢复、窗口缩放和退出，另一个订单保持原状态。未启动云端执行器，未验证生产部署、真实公网下载或 TB 级交付。后续验收沿用 [Issue #4](https://github.com/bioinfo-truth/fast-transfer/issues/4) 和 [Issue #7](https://github.com/bioinfo-truth/fast-transfer/issues/7)。

## 2027-01-02 整 Run 选源预览试验

独立开发分支已测试 `select-source`，尚未并入正式发行包或生产调度器。默认继续交付 ENA FASTQ。调用方明确接受标准 SRA 时，才评估公开、无额外费用且有独立校验依据的归档。已有交付、测试副本、断点、暂停或未知写入的 Run 整体保留。不同格式的文件不能共用断点或校验值。

默认只处理本地快照。单 Run 探测可读取公开元数据和每个来源至多 64 KiB 样本。小样本测速仅用于初筛，整文件吞吐量需单独测量。真实队列切换前还需重新核对订单、预算和交付格式。此轮验证了快照回放、匿名范围读取、计划生成和模拟校验失败处理，没有切换生产队列。

接受标准 SRA 交付的任务按 Run 编号、归档字节数和来源提供的 MD5 验收。自动选源和交付均无需先转换为 FASTQ 或与 ENA 文件逐条比对。明确要求 FASTQ 的订单仍按原格式交付。

## 整 Run 自动选源的生产规则

在明确接受标准 SRA 的队列中，调度器优先为整 Run 尚未启动的任务选择 NCBI S3 匿名公开归档，经百度网盘交付。只要任一端已有尝试、断点、交付记录、暂停、隔离或待核实的写入，整 Run 就保留原订单。已有测试副本单独核对，避免重复下载。派单前须在锁内复查，不能仅凭先前的快照切换。

新路线用独立白名单限制归档和字节范围，与原队列共用预算。逐单核对存储峰值和请求余量，按可用空间选择窗口大小。额度不足时推迟派单，禁止自动转入付费渠道。归档通过编号、大小和官方 MD5 核验后按 Run 记一次交付，不把它记作已下载的 FASTQ 文件。

## 窗口性能的本机验收

调整生产策略前，先在本机分别计时读取源文件、中转写入与回读、授权、桥接摘要、网盘上传与下载、接收校验、清理和整文件复核。嵌套调用只计各自独占时间。端到端平均速度无法定位哪段网络较慢。

本机使用约 273 MB 合成数据和 HTTP 回环端点，每档窗口重复三次。16 MiB 与 256 MiB 的总耗时中位数分别为 5.43 秒和 4.97 秒。另在模拟授权阶段每窗注入 100 毫秒，17 窗和 2 窗分别测得 1.703 秒和 0.200 秒。测试验证了固定延迟的归属，未测量真实云服务、跨境网络或生产调度等待。窗口大小对真实交付的影响仍待实测。

## S3 与 R2 互斥选路

新订单的设计目标是按来源二选一。选择 NCBI S3 时，海外节点按范围读取公开归档，直接上传百度网盘，跳过 R2 的写入、回读和清理。选择 R2 中转的订单沿用独立路径。直传仍可分窗，以控制节点临时磁盘占用和重试成本。已启动的订单保持原路径，上传结果不明时先对账，禁止自动换路重发。

本机原型使用合成文件和回环端点，禁用 R2 后完成分窗和整文件校验。该轮仅覆盖模拟端点，后续实测见下文。

新建 S3 直传订单从第一窗起固定使用 **256 MiB**。尾窗只传剩余字节，小于一窗的文件一次传完。可用空间不足时保留原计划，等待资源恢复，不逐级缩小窗口。旧订单继续按原窗口和断点接续。这项规则已用于新建的直传订单。

ENA 等普通源站的默认交付路线为源站 → 海外节点 → R2 → 百度网盘 → 本地。R2 直达本地保留为备选。NCBI S3 直传仍跳过 R2。

多文件并行的候选方案是两个文件各使用一个在途窗口，文件内按顺序推进。S3 直传原型已在本机模拟源站与上传端，同时处理两个 256 MiB 窗口，分别核验回执和临时文件清理。真实网盘同时提交、总吞吐改善和生产调度仍待验证。

## 跨文件流水线

本机直传原型默认同时处理两个文件。每个文件依次读源、上传、回读校验和清理，确认清理后才进入下一窗。不同文件可以交错执行这些阶段。上传和回读各自最多占用一个通道，因此可以在上传一份文件时回读另一份。临时空间不足时先减少并行文件数，仍不足就等待。每批按实际经过时间计算总吞吐，分阶段耗时分别记录，不能把重叠阶段相加当作总时长。

本机使用相同两份公开归档（合计约 159 MB），从 S3 直传百度网盘后完整回读并清理。先串行、再双槽，各测一轮。两轮都核对了实际上传分片字节数、大小、MD5、SHA-256 及远端删除结果。

| 整批测量 | 串行 | 双槽 |
|---|---:|---:|
| 含清理总耗时 | 72.24 秒 | 57.69 秒 |
| 有效吞吐 | 2.20 MB/s | 2.76 MB/s |

本轮双槽总耗时减少 20.1%，吞吐提高 25.2%。两份归档都小于 256 MiB，结果仅反映本机小文件同组对照。生产端已为未启动的合规订单启用直传调度，旧订单按原计划完成。生产跨窗验收结果见下文。

首批生产任务同时启动两个文件，各有一个 256 MiB 首窗和一个尾窗。原接收端 180 秒超时导致两个首窗均未能及时接收。修复后将接收时限调至 1,400 秒，失败时保留暂存文件。按原网盘文件 ID 和提交回执逐一恢复，未重复读取源站首窗或重新上传。两份文件均通过官方 MD5 和独立 SHA-256 核验，四个网盘分片均已确认删除，中转与接收端暂存载荷已清理，R2 操作为零。此次验证覆盖跨窗交付和异常恢复。由于恢复阶段顺序执行，生产并行增益仍待测量。

### 网盘接收端并发对照

在原队列两个不同文件的 256 MiB 首窗上分别测试 8 路与 100 路并发上限，下载进程耗时分别为 31.82 秒和 29.66 秒，含校验清理分别为 45.45 秒和 44.04 秒。每档仅一次，未复现历史慢窗，无法据此确定最佳并发数。保留原 100 路上限。历史主机采样未见整机饱和，缺少当时逐连接和分段记录，慢因未定。

接收端已增加分阶段计时，下载期间每 10 秒采样进程读写量和连接数。进程读写量用于判断是否持续推进，不直接当作已验收字节数。监测已通过离线测试，待自然订单验证。
