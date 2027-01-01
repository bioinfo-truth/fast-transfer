# 客户端候选验收记录

本轮使用 [08d4452](https://github.com/bioinfo-truth/fast-transfer/tree/08d44520568fe0f5a1afa2aad15ab68bf89d29af) 的 `0.5.0-dev` 离线包。功能见 [PR #24](https://github.com/bioinfo-truth/fast-transfer/pull/24)，基础 CLI 见 [PR #22](https://github.com/bioinfo-truth/fast-transfer/pull/22)。证据来自一台 Linux x86_64 开发服务器、无外部网卡的全系统虚拟机与合成文本。真实部署、费用和大批量公网速度仍待验证。未发布正式版本。

## 可复核的结果

| 检查 | 结果 | 核对范围 |
| --- | --- | --- |
| 干净检出 | 784 项禁网、24 项 SSE、14 项 HTTPS 回环通过 | 客户端候选，另有原生安装与浏览器测试 |
| 临时集成 | 1,183 项禁网、24 项 SSE、14 项中转回环、14 项客户端 HTTPS 回环通过 | 在另一份临时检出合入冻结的 [M1 候选 461e095](https://github.com/bioinfo-truth/fast-transfer/commit/461e09555bd0a9c2310fad01faa6045d05013a78)，包含上一行的用例 |
| Python 兼容 | 3.10.21、3.11.16、3.12.14、3.13.15、3.14.4 每版各通过 259 项 | 相同客户端子集，按解释器分别运行 |
| 恢复 | 1,000 个文件首轮完成 995 个，补齐只请求 5 个，再次核对请求数为 0 | 合成响应。HTTPS 回环另测断点、并行乱序、版本变化与校验错误 |
| 分架构打包 | 两包各自重复制作的字节一致，各有 35 个清单条目 | 使用相同原生输入和打包环境。重新编译原生程序需另记摘要 |
| Linux 原生 | x86_64 解压后通过 9 项原生程序测试、7 项安装测试。ARM64 虚拟机内通过安装、换版和双向回滚 | 移走构建环境或使用无 Python 的 PATH，复核原任务与标签。ARM64 实机待验 |
| 交付与回滚 | OpenSSH 回环完成安装、升级、回滚。首次交付两个文本文件，再次交付识别出两份已有文件 | 两个独立冲突场景均保留冲突文件并交付同批另一份。未连接异机 |
| 容器 | Docker 29.1.3、Compose 2.40.3 在 x86_64 虚拟机按仓库 Dockerfile 构建，7 个一次性容器通过 | 已预载官方 `python:3.13-slim`，非特权前台执行、默认禁网、跨容器索引、拒绝后台下载和退出清理 |
| 界面 | Chromium、Firefox、WebKit 各通过 320、390、822、1130、1440 像素视口及交叉操作 | Linux 自动化浏览器，不能代替真实移动设备 |
| MCP | TypeScript SDK 1.30.0 对 x86_64 原生版和 Python zipapp 各完成两个 stdio 会话、17 次调用 | 默认只读、任务范围、确认、不可见任务、复验与输出脱敏 |

全量测试使用已审核的本机 SDK 编码 helper。先从干净检出列出受版本管理的 `tests/test_*.py`，除单独运行的 `test_mcp_local_http.py`，其余模块传给 `tests/support/run_workflow_isolated.py`。执行前可用 `./ft doctor .` 检查工作卷，另核对系统卷与测试临时目录。第一次回归时，虚拟机文件及浏览器缓存挤占了临时卷，触发已有空间保护。将测试资产移至容量充足的本地卷后，重新从干净检出运行，保留原有空间要求。

## 从用户视角检查

三组评估由子智能体用合成数据独立执行，后续回归覆盖了据此修复的入口。真实用户试用仍待安排。

| 使用者 | 遇到的问题 | 候选行为 |
| --- | --- | --- |
| 首次在服务器运行的研究生 | 安装、空列表和查任务需要额外查文档 | 无需管理员权限即可运行或预览安装。`demo --local` 用完即清理，`-o practice` 可保留任务，`status @ID --watch` 跟踪状态 |
| 批量处理文件的分析人员 | 只看失败项会遗漏未执行文件 | `report --problems-only` 列出待处理项。`verify --problems-only` 从磁盘复验。2,107 个合成文件的暂停案例中，正确列出 1,712 个待核项 |
| AI 与脚本调用方 | 任务不可见、索引整体不可读和协议输出混杂时难以判断 | 分开报告任务与索引异常。MCP 启动错误写到标准错误，脚本按索引分页取回失败项。两个客户端同时启动同一任务只允许一个执行者 |

## 复测入口

- [离线包制作](../client-bundle.md)、[安装](../install-client.md)和 [SSH 部署](../deploy-client.md)给出准备条件与回滚方法。
- [本机 Web](../local-web.md)、[MCP](../local-mcp.md)与 [Compose](../../deploy/client/README.md)列出单入口检查脚本。容器基础镜像在本轮的 Linux amd64 清单摘要为 `sha256:493c6c74ffc9a9c235ac232846b1fef2820e08dcdf3ac3218b31a9ca074ff66d`，标签后续可能变动。
- 下面的合成批量测试使用 Linux 和 libseccomp。多端检查另需已安装的 Python Playwright 和三个浏览器引擎，支持追加 `--chromium`、`--firefox`、`--webkit` 指定各自可执行文件。`FT_CLIENT` 指向核对过来源和摘要的程序。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py local_batch_acceptance
python3 -IB tests/support/check_client_sessions.py --client "$FT_CLIENT"
```

多端检查使用同一任务和不同浏览器。打开取消确认后从 MCP 暂停，旧请求必须返回 `409 stale_job`。临时移走一个合成文件后，CLI、Web 和 MCP 均能识别复验失败，上次执行结果仍为已完成。恢复文件后再次复验。重启本机 Web 服务并复用端口，旧会话应被拒绝，暂停状态应保留。

## 本轮构建指纹

记录的是这一轮创建并解压核对的内部验收产物。归档未上传到 Releases。以下摘要不能代替正式发布流程和签名。

| 文件 | SHA-256 |
| --- | --- |
| `fast-transfer-linux-x86_64-08d4452.tar.gz` | `a987e869de8ece0425d08c4717a201b59305c8f93d304b6cb2308a595d283d1b` |
| `fast-transfer-linux-arm64-08d4452.tar.gz` | `619c95a0fb1f21193aaa9fa4ef2fd3c802650b8608be3c4789f7fc9d6a907071` |
| `ft`，x86_64 | `e876183b661da93a370b6816bbbf9ebf53d06bc2c9d88af40b5a3c5c09eed07f` |
| `ft`，ARM64 | `4a69690ed68d236f47ec118343bbe0f50e2b351684e798c4c9a14f70d20721eb` |
| `ft.pyz`，两包相同 | `461a81f9a715bd7d9c30e6a46fa4e72d5cb14823cda3ccdc8ba0d1d5ef9667e6` |

## 尚需验证

按[路线图](https://github.com/bioinfo-truth/fast-transfer/wiki/Roadmap)分别跟踪目标主机切换与恢复、ARM64 实机、Windows、Apple Silicon、NAS、真实服务授权、端到端吞吐与持续运行。原生包不含 boto3。可选本地格式转换使用具备相应工具的 Python 环境。R2 三天自然过期只记在[部署后观察 #23](https://github.com/bioinfo-truth/fast-transfer/issues/23)，本轮没有创建探针或写入真实云存储。
