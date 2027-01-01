# 本地复验与交接报告

交给同事或下游脚本前，先在任务所在机器运行 `local verify`。它逐个读取清单中的成品，复算摘要。想快速查看上次运行的结果，用 `local report`。这两条命令都支持任务目录或已登记的 `@ID`，全程离线。除明确指定的导出文件外，命令不会写入任务记录、成品或临时文件。

```sh
ft=./dist/fast-transfer
"$ft" local report ./batch
"$ft" local report ./batch --problems-only -o ./unfinished.tsv
"$ft" local verify ./batch --json
"$ft" local verify ./batch -o ./handoff.tsv
"$ft" local verify ./batch --problems-only -o ./missing.json
```

## 交接前检查

1. 先让任务执行进程停止。复验独占执行锁，遇到 `job_busy` 时可用 `local status ./batch --watch` 查看正在执行的任务。读取上次记录不需要等待任务完成。
2. 机器处理时要求命令退出码为 0，且 JSON 的 `mode` 为 `verify`、`state` 为 `complete`。脚本需要逐文件结果时请保留完整列表。复验只判断本地清单中的文件，不确认远端送达、领取或清单外文件。
3. 若任务原先已完成、文件后来被移走，`report` 仍会显示原来的 `complete`。此时 `verify` 会报告缺项，原任务状态不变。确定允许访问公开源后，可对已完成、部分完成或失败的任务执行 `local retry ./batch` 补齐，再复验。
4. 对未运行、已暂停或已取消的任务，也能单独核对本地文件。复验通过不会启动任务、修改记录或恢复已取消的任务。

## 从大批次中找出未通过项

任务暂停或仍在执行时，用 `local report @ID --problems-only` 列出上次记录中尚未通过的项目，包括等待、下载、核对和失败。交接前用 `local verify @ID --problems-only` 重新读取整批文件，找出当前缺失、内容冲突或无法安全读取的文件。两种筛选均保留原清单的零起始索引、整批状态和计数。筛选只改变输出，复验仍检查全部文件。

例如 2,107 个文件中有 1,186 个记录为已通过，其余 921 个等待处理。此时 `report --problems-only` 列出 921 项，`report --failed-only` 的失败列表为空。已经放回本地的文件可能在新复验中通过，任务记录仍保持原状态。反过来，完成后移走文件也不会改变上次报告。判断当前能否交接时，请核对复验模式、退出码和整批状态。

| 逐文件原因 | 处理建议 |
| --- | --- |
| `local_file_missing` | 在目标目录中找不到成品。检查是否已移走，按原任务状态决定是否补传。 |
| `local_file_conflict` | 长度、清单摘要或历史收据不符。核对 `mismatch`，确认后另行移走冲突文件。 |
| `unsafe_local_job`、`unsafe_local_file` | 检查所有者和权限。使用当前用户私有的普通文件，避开符号链接、额外硬链接和特殊文件。 |
| `local_file_changed`、`local_read_failed` | 文件发生变化或读取失败。停止其他写入，检查本地存储后重新复验。 |

复验按文件流式计算，遇到一项失败继续检查其他项。复验结束前再检查通过文件的身份、时间和长度。其他程序仍能修改文件，交接期间应避免并发写入。大文件需要完整读盘，耗时取决于存储性能。

## 导出与字段

- 使用 `--json` 获取单行 JSON。用 `--format tsv` 将表格写到标准输出。指定 `-o FILE` 后，后缀 `.tsv` 默认导出 TSV，其他后缀默认导出 JSON。可用 `--format` 指定文件格式，并同时用 `--json` 在终端获取 JSON。
- 导出到已存在的父目录，使用支持硬链接的本地文件系统。只新建当前用户可读写的文件，已有名称、任务内部的 `.ft` 和清单中的成品路径均受保护。准备交接时单独复制选定成品和报告，保留原任务目录的私有权限。
- 默认 `path` 相对任务目录。仅在本机需要定位文件时使用 `--absolute-paths`，例如 `local report @1234abcd --absolute-paths --json`。报告省略源链接、审核说明和私有索引。文件名、版本和摘要仍可能敏感，分享前请复核。
- `--failed-only` 只列 `phase=failed` 的条目，`--problems-only` 列出所有 `phase` 不等于 `verified` 的条目。两个选项互斥。复验只有通过和失败两种结果，因此两种筛选返回的文件相同。
- 使用 `--problems-only` 时 JSON 标明 `problems_only=true`。未通过数等于 `total - completed`，其中已判定失败的数量是 `failed`。该模式的 TSV 在原有列后追加 `total`、`completed`、`failed`、`total_bytes` 和 `verified_bytes`。没有未通过项时，JSON 的 `files` 是空数组，TSV 只写表头。如需同时取得整批计数，可用 `--json -o FILE.tsv`。
- TSV 每个文件占一行，控制字符转为可见转义，可能触发表格公式的值在开头加单引号。脚本需要保留原值时优先使用 JSON。看起来像网址或绝对路径的版本字段会显示为 `[redacted]`。

JSON 的 `schema_version` 为 1。`mode` 区分 `report` 与 `verify`，`generated_at` 为报告生成的 UTC 时间。`recorded_state` 是读取时的任务状态，`state` 是本报告的结论。`total`、`completed`、`failed`、`total_bytes`、`verified_bytes` 描述文件数和字节数。

`manifest_sha256` 是规范化后的任务清单摘要，可与[本地版本目录](local-catalog.md)中的摘要核对。任务有来源记录时，`provenance` 可包含类型 `kind`、目录引用或公开编号 `accession` 和获取时间 `retrieved_at`。旧任务可能没有这些字段。TSV 将这三个字段分列。清单中已有的 `study_accession`、`sample_accession`、`run_accession`、`file_type` 会按文件保留，缺失值不做推断。

每项的 `checksum_origin` 标明校验值来自已审核清单（`reviewed_manifest`）、用户输入（`provided`）、公开 HTTPS 链接的 HEAD 响应（`https_head`）或 ENA 文件报告（`ena_file_report`）。本机演示任务的 `provenance.kind` 为 `demo`。每个文件包含 `name`、`path`、预期字节数 `size`、`source_version` 和源方摘要 `source_checksums`。TSV 将源方摘要拆成 `source_md5` 与 `source_sha256`。已通过的文件另列本机计算的 `md5` 和 `sha256`。本机同时计算两种摘要，源方可能只提供其中一种。复验会核对源方提供的全部摘要和已有成功收据。原来的 `recorded_phase`、`recorded_reason` 与本次的 `phase`、`reason` 分开记录。

成功读取上次记录时 `report` 退出码为 0。`verify` 全部通过返回 0，存在缺项或冲突时返回 2，故障报告仍可导出。输入被拒绝或导出失败时请检查错误对象中的 `reason`。
