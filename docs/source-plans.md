# 从编号、版本或链接开始

以下命令中的 `ft` 是用 `python3 -ISB scripts/build-client.py --output ./ft` 构建的客户端。使用 `./ft` 或把可执行文件放在 PATH 上。建议先完成[离线体验](local-quickstart.md)。

## 先看清单

```sh
./ft plan "$ACCESSION" -o selected.json
./ft get "$ACCESSION" --metadata-only -o samples.tsv
./ft plan "$ACCESSION" --ena-report saved-response.json --json
```

- `ACCESSION` 可以是公开 Run、项目、实验或样本编号。按[ENA 文件报告接口](https://ena-docs.readthedocs.io/en/latest/retrieval/programmatic-access/file-reports.html)查询 read_run，向固定 HTTPS 域名发起一次元数据请求。计划不会调用文件下载器。离线导入的是相同接口的原始 JSON 数组。字段见[解析器](../fast_transfer/ena.py)的 `FIELDS`。
- `--metadata-only` 只输出公开记录，保留项目、样本、Run、实验、布局、平台、样本别名和日期，不推断分组。录入的受限项仅保留状态及定位依据。缺少公开证据、样本映射、文件长度或摘要时列出问题，不把短暂失败视作源站没有文件。
- 默认保留全部可核对的 FASTQ.gz。配对至少要同时有同一 Run 的一端和二端。附加文件按原清单保留。仅有归档候选时在计划中标记 `sra_conversion_required`。符合条件的前台获取可调用[已有的本地转换工具](local-archive.md)。没有可用工具时，明确列出缺项，继续处理同批中可直接获取的文件。不会自动安装依赖。
- 计划和元数据文件均不覆盖旧文件。`-o` 加 .tsv 后缀自动选用表格，显式 `--format` 优先。TSV 每个文件一行，纯元数据时每个 Run 一行。保留完整私有 JSON 供复查和重放。
- **计划可能含完整来源 URL、样本元数据和审核备注。** 请保存在私有目录，分享核验结果优先使用[任务报告](local-report.md)。API 和离线导入来源分别标记为 api 和 file。不受信任的文件须在执行前单独确认来源。

## 选择版本或直链

```sh
./ft catalog add tables@r1 manifest.json
./ft plan tables@r1 -o approved.json
./ft plan "$PUBLIC_HTTPS_URL" --size "$BYTES" --sha256 "$SHA256" -o link.json
```

[本地版本目录](local-catalog.md)接收符合原有审核规则的 v1 清单。唯一可用版本可按名称选择，多版本时要求指定。不会安装、解压或建立数据库索引。直链须为无凭据和查询参数的公开 HTTPS 文件。文件名默认取路径末段，也可用 `--name` 指定。预期字节数和可信 MD5 或 SHA-256 缺失时，只返回待补全信息。直链与 ENA 计划采用 `schema_version=2`、`scope=local`。该清单不具备私有订单或云端转发授权。

### 自动补充直链信息

```sh
./ft plan "$PUBLIC_HTTPS_URL" --probe -o link.json
./ft get "$PUBLIC_HTTPS_URL" --probe --sha256 "$SHA256" -o batch
```

只有显式选择 `--probe` 才向直链发送 HTTPS HEAD 请求，不读取响应正文。每次重定向重新检查目的地，最多跟随三次。源站拒绝 HEAD 时请改用手工提供的可信长度和摘要。使用 `get --submit-only --probe` 时同样会发出请求。在 Compose 里须选用显式联网配置。

源站提供可用的 `Content-Length` 时可自动补全长度。补充 SHA-256 时仅接受 [RFC 9530 的 Repr-Digest](https://www.rfc-editor.org/rfc/rfc9530.html#appendix-B.2) 或明确标记 `FULL_OBJECT` 的 [S3 响应摘要](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html)。不把 ETag、HEAD 空正文的摘要或组合分片摘要当成整文件校验值。若请求里已指定长度、SHA-256 且与探测结果冲突，停止并提示核对版本。提供的 MD5 保留供下载后核对。

探测取得的摘要在输出中标记为 `https_head`。同一站点的长度和摘要便于校验传输过程。对来源真实性有额外要求时，仍应另行核对可信发布记录。请求未补全必要信息时计划保持 `review`。保存为可执行 JSON 后可以离线重放，无需再次探测。

## 执行和复验

```sh
./ft get selected.json -o batch --submit-only
./ft local run batch -b
./ft local status batch --watch --json
./ft local verify batch --format tsv -o verified.tsv
```

`get INPUT -o DIR` 默认前台执行。可指定 `-b` 后台运行，或用 `--submit-only` 先离线保存解析好的任务。直接传入编号时仍需查询 ENA 元数据。重放 JSON 计划沿用文件快照，不重新解析编号。计划摘要用于检测内容是否被修改，无法证明提供者身份。校验失败或存在缺项时拒绝整单自动执行。进入任务后，单个文件失败不阻止其余文件继续，详见[本地任务](local-jobs.md)。ENA 元数据副本保留在任务目录的私有 `.ft/metadata.json`。

`get` 的 `--config policy.json` 支持下列开发默认值。整单超过任一触发阈值时需交互确认。脚本可在审核后传 `--yes`。该选项仅确认数据量，不放宽空间预检、单文件上限、访问条件或云端授权。单文件上限和超时也可通过 `--max-file-bytes` 和 `--timeout` 覆盖。

```json
{"confirm_above_bytes":50000000000,"confirm_above_percent":30,"max_file_bytes":1073741824,"timeout":1800}
```

## 解析器契约

计划 `plan_version=1` 提供 `kind`、`origin`、`accession`（编号或目录引用）、UTC 的 `retrieved_at`、`records`、`issues` 与 `manifest`。源报告的版本和日期独立于本次获取时间。每条可用记录可关联多个文件名。清单逐文件列出名称、来源、来源版本、URL、字节数、校验依据及摘要。来源中的 `file_type` 区分 fastq 和 sra，`access` 区分 public、unknown 和 controlled。由 ENA 明示的归档候选仅在记录的 `archive_candidates` 中。只有 `ready` 计划能进入下载。纯元数据为 `metadata`。有待核对项为 `review`，退出码 2。语法错误或不安全输入返回拒绝原因。

[独立解析器测试](../tests/test_ena.py)使用固定合成记录，覆盖错配、缺失、重复、来源限制、异常响应和超时。当前服务器另以 ENA 文档示例对应的公开项目核对两种模式，均得到 4 组相同的项目、样本和 Run 映射。普通计划列出 4 个候选文件，元数据模式列出 0 个文件。该次观察只覆盖元数据接口，不代表文件可达性、实际带宽、所有项目覆盖率或再分发许可。
