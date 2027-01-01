# 本地版本目录

课题组经常复用同一批公开资料时，可以给已审核的 v1 清单指定一个名称和版本。每台机器、每个用户维护自己的目录。初始目录为空。新增、列举、查看目录均在本机完成，不访问数据源，也不下载文件。

## 录入和选取版本

以下示例使用占位名称 `tables`。先准备自己的[公开文件清单](mvp-input-contract.md)，核对文件长度、源方摘要、公开性和使用依据。

```sh
ft=./dist/fast-transfer
"$ft" catalog add tables@2026.12 ./manifest.json
"$ft" catalog list
"$ft" catalog list tables --json
"$ft" catalog show tables
"$ft" catalog show tables@2026.12 --json
"$ft" plan catalog:tables@2026.12
```

只指定名称时，`catalog show tables` 列出该名称下可选的版本。只有一个可用版本且无其他同名记录时，plan 和 get 可直接使用名称，清单会锁定这次选择的版本。有多个版本时须写明版本。输入可以写成 `tables@2026.12`，建议使用带前缀的 `catalog:tables@2026.12` 明确指定目录。核对规划结果并确认允许访问公开来源后，可将同一引用交给 `get`。

名称与版本分别长 1 到 64 个 ASCII 字符，以字母或数字开头。可包含字母、数字、点、下划线和短横线，版本还允许加号。名称统一转为小写，版本区分大小写。例如 `Tables@r1` 和 `tables@r1` 对应同一条记录，`tables@R1` 是另一条记录。

版本标签由录入人指定，代表整批文件。单个文件的源方版本仍来自该文件的 `source.version`。同一批资料可以包含多个来源版本。录入前请核对标签和清单内容。目录不向发布方查询最新版本，也不会自动更新条目。

## 录入限制与冲突

- 只接受明确指定的 v1 JSON 清单普通文件。沿用本地审核规则，上限为 5,000 个文件、16 MiB 清单。缺少源方摘要、版本或审核依据时，请先补齐清单。通过格式审核后，文件的实际内容仍需在获取时核验。
- 导入时保存清单副本。以后移动、删除或修改原始 JSON 文件均不影响已登记版本。版本有变化时，准备新清单并换一个标签新增。
- `catalog_version_exists` 表示原版本已包含相同内容。`catalog_version_conflict` 表示该版本对应另一份清单。两种情况都保留原记录，并返回非零退出码。
- `catalog_not_found` 时检查当前用户、目录和版本拼写。记录损坏、权限不符或内容与标签不符时，列表将相应条目标为 `unavailable`。直接读该条目会得到 `catalog_entry_invalid`，其他版本仍可读取。

## 交接和存储

`catalog list --json` 在 `items` 中按引用名列出各版本。每条有效记录包含 `reference`、`name`、`version`、`total`、`total_bytes` 和 `manifest_sha256`。`catalog show NAME@VERSION --json` 还会列出各文件名、字节数、源方版本和预期摘要。目录和[复验报告](local-report.md)都使用规范化清单的 SHA-256，便于核对是否基于同一份清单。该值受字段内容和文件排列顺序影响，忽略原始 JSON 的缩进与对象键顺序。它不能证明发布方身份。

目录保存在 `$XDG_STATE_HOME/fast-transfer/local-catalog/`，未设置时使用 `~/.local/state/fast-transfer/local-catalog/`。目录和记录须由当前用户独占。写入需要支持目录锁和同卷硬链接的本地文件系统。目录中的原始清单包含源链接与审核说明，请保留私有权限，不要直接分享目录。命令输出省略源链接和审核说明。需要向他人交接时，可使用 `local verify DIR -o ./handoff.tsv` 生成文件核验报告。
