# 在 Linux 个人账号中安装和回滚 ft

已经拿到 [Linux x86_64 或 ARM64 原生包](native-client.md) 和 `install-client.sh` 时，可以直接在目标服务器的终端操作。无需 Python 或管理员权限。固定入口是 `~/.fast-transfer-client/ft`，安装不会修改 PATH、登录脚本、已有系统程序或任务索引。脚本只读取本地文件，不下载软件。

下面假设两个文件都在当前目录，客户端文件名为 `ft`。在源码仓库执行时，将 `./install-client.sh` 换成 `scripts/install-client.sh`。请先从可信来源取得安装脚本，并按发布记录核对脚本本身。客户端文件可以没有执行权限。

## 预览与一行安装

```sh
sh ./install-client.sh --client ./ft
```

`Plan only` 会列出包类型、入口和本地计算的 SHA-256，不会启动候选客户端或写入安装目录。无 Python 的服务器应根据 `uname -m` 看到 `Linux x86_64 native` 或 `Linux aarch64 native`。请从**可信发布记录**另取该构建的完整 64 位 SHA-256 和版本号。不要直接复制预览里的摘要充当可信凭据。填好下列变量后，最后一行完成安装或升级。

```sh
release_sha=''
release_version=''
sh ./install-client.sh --client ./ft --sha256 "$release_sha" --version "$release_version" --apply
```

若留空、摘要不符或版本检查失败，入口不会切换。看到 `Install verified` 后，保存版本号和完整摘要。同一版本号可能对应不同构建。升级时还会显示 `Previous SHA-256`。

```sh
~/.fast-transfer-client/ft --version --json
~/.fast-transfer-client/ft demo --local
~/.fast-transfer-client/ft jobs
```

演示会在本机核验两个微小文本文件，再清理临时任务。如需练习面板和任务管理，请在可写目录运行 `~/.fast-transfer-client/ft demo --local -o practice`，选用尚不存在的目录名。随后可用 `~/.fast-transfer-client/ft board --once` 查看它。

## 一行回滚

使用旧包对应的可信版本号与摘要。无需找回最初下载的文件。先省略 `--apply` 预览，确认后运行最后一行。

```sh
old_sha=''
old_version=''
sh ./install-client.sh --rollback --sha256 "$old_sha" --version "$old_version"
sh ./install-client.sh --rollback --sha256 "$old_sha" --version "$old_version" --apply
```

`Rollback verified` 表示保留包已重新核对并成为当前入口。运行中的任务不会重启。任务数据不会随客户端降级，请先确认旧客户端能读取现有任务格式。

## 运行条件与排错

目标系统需提供 `/bin/sh`、`flock` 和常用 GNU coreutils。原生包要求兼容的同架构 Linux 动态库，Python zipapp 额外需要 Python 3.10 或更高版本。HOME 所在文件系统需允许执行、硬链接、目录锁与原子改名。

本机与 [SSH 部署](deploy-client.md)共用私有目录、锁和切换程序。版本文件按 `ft-完整摘要` 保留，安装目录权限为 0700，版本文件为 0500。脚本核对包的摘要与平台，在临时 HOME 中运行 `--version --json`，再次核对摘要后才原子切换 `ft` 符号链接。安装和回滚都需要显式 `--apply`。

| 提示 | 下一步 |
| --- | --- |
| `SHA-256 mismatch` | 核对本地文件与可信发布记录，保留当前程序 |
| `Client version check failed` | 核对版本号、平台动态库与 HOME 的执行权限 |
| `Unsafe HOME or unrelated installation` | 检查 HOME 是否归自己所有、有无组或其他人写权限。保留同名的无关目录，不要强行覆盖 |
| `No retained package` | 核对旧版完整摘要。若本地旧包已缺失，用可信原件按安装流程操作 |
| `holds the lock` | 等本机或 SSH 端安装完成，再核对当前版本 |

若命令意外中断，先用 `readlink ~/.fast-transfer-client/ft` 查看指向的摘要，再与可信发布记录核对。勿直接删除安装目录，里面保留着回滚所需的旧包。

## 开发验收

从仓库根目录运行。第一条使用合成包，第二条额外执行你明确指定的可信原生包。若只有一份原生构建，可省略 `--previous-client`。测试用独立的临时 HOME 和内核禁网规则，直接在本机模拟部署程序的输入输出，不建立 SSH 连接。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_install_client
python3 -ISB tests/test_install_client.py --client "$trusted_ft" --previous-client "$older_ft"
```

本机已验证无 Python 的 PATH 下安装、跨构建切换、回滚与原练习任务复核。尚未验证其他发行版、真实共享文件系统或异机部署。
