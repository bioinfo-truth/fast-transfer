# 通过 SSH 安装与回滚单文件客户端

适用于已获授权的 Linux 个人账号。脚本只管理该账号下的 `~/.fast-transfer-client/`，入口是 `~/.fast-transfer-client/ft`。旧包按完整 SHA-256 保留。部署和回滚都不会修改系统安装、登录配置、任务目录或本地索引。

本机直接安装可使用[本机安装脚本](install-client.md)。SSH 部署与本机安装共用同一段接收程序，客户端在连接前会检查脚本区间的摘要。请保留脚本文件名和 Unix 换行。

## 1. 在自己的电脑上预览

本机需要 Python 3.10 以上版本、OpenSSH 客户端、同目录下来自同一版本的 `scripts/deploy-client.py`、`scripts/install-client.sh` 和可信的单文件客户端。服务器需要 Linux、`/bin/sh`、`flock`、常用 GNU coreutils 和可执行程序的私有 HOME，文件系统需支持硬链接与原子改名。

| 客户端 | 目标服务器要求 |
| --- | --- |
| [原生单文件包](native-client.md) | Linux x86_64 或 ARM64（aarch64），架构和动态库与该构建兼容。安装、切换及运行都可在没有 Python 的服务器上完成。 |
| Python zipapp | 目标服务器的 `PATH` 中有可执行的 Python 3.10 以上版本。 |

下面的 `lab-transfer` 是示例，请替换成已核对主机密钥、已配置非交互登录的 SSH 别名。用户名、端口和密钥配置由本机 SSH 管理。把 `client` 改成手上的包路径。

```sh
host=lab-transfer
client=./dist/fast-transfer
python3 -ISB scripts/deploy-client.py --host "$host" --client "$client"
```

看到 `Plan only` 时，脚本只读了本机文件，没有执行客户端或发起 SSH 连接。核对目标、路径和本机计算的 SHA-256。请从可信发布记录取得**预期摘要**和**版本号**，不要把待验证文件自己的摘要当成发布凭据。

## 2. 授权后安装或升级

下列命令带有 `--apply`，会实际连接服务器。把两个变量换成发布记录中的值后执行。留空会在本机停止。

```sh
sha256=''
version=''
python3 -ISB scripts/deploy-client.py --host "$host" --client "$client" \
  --sha256 "$sha256" --version "$version" --apply
```

看到 `Install verified` 后，保存本次版本号和 SHA-256。升级时还会显示上一个包的 `Previous SHA-256`。在服务器的已有登录终端中执行下面的命令，核对版本并查看本机任务。

```sh
~/.fast-transfer-client/ft --version --json
~/.fast-transfer-client/ft local list
```

脚本使用批处理模式和严格主机密钥核对，关闭转发。远端只接收固定的 shell 程序和通过标准输入发送的部署数据。它核对完整摘要、包格式、目标平台及属主执行权限，在临时 HOME 中执行候选包的 `--version --json`，再核对一次摘要。通过后才切换入口。独立目录权限为 0700，安装文件为 0500。重复安装相同的包会重新核验。目录锁防止两次部署同时切换。

## 3. 明确选择要回滚的版本

使用原来保存的摘要和版本，尤其要留意**同一版本号可能对应多个构建**。回滚只使用仍保留在目标账号中的包。先预览。

```sh
old_sha256=''
old_version=''
python3 -ISB scripts/deploy-client.py --host "$host" --rollback \
  --sha256 "$old_sha256" --version "$old_version"
```

核对无误且获得回滚授权后，再执行带 `--apply` 的命令。

```sh
python3 -ISB scripts/deploy-client.py --host "$host" --rollback \
  --sha256 "$old_sha256" --version "$old_version" --apply
```

`Rollback verified` 表示旧包已通过摘要与版本检查并成为当前入口。可以切换到另一个原生构建，也可以回到 Python zipapp。若旧包依赖的 Python 不可用，工具会保留当前入口。回滚不会恢复或迁移任务数据，也不会重启已运行的进程。跨版本重新操作任务前，先核实旧客户端是否支持对应的任务格式。

## 出错时先看这里

| 提示 | 下一步 |
| --- | --- |
| `local SHA-256 mismatch` | 尚未连接服务器。核对本机文件和发布记录。 |
| `Remote SHA-256 mismatch` 或 `Client version check failed` | 候选包未激活。核对摘要、版本和服务器的 Python 环境。 |
| `Unsafe or unrelated installation` | 检查 HOME 所有者、写权限和独立安装目录。HOME 不应允许组或其他用户写入。安装目录必须为本人私有的 0700 目录，不要覆盖同名的其他安装。 |
| `No retained package` | 核对旧摘要和目标别名。旧包缺失时，需找回可信原件，按安装步骤重新核验。 |
| `No verified reply` | 连接断开或回执异常时，结果可能未知。核对别名和主机密钥。在已有登录终端用 `readlink ~/.fast-transfer-client/ft` 查看实际指向的 `ft-完整摘要`，再查版本。避免盲目重试。 |

## 验收范围

在带 libseccomp 的 Linux 环境运行以下测试。它使用隔离的临时 HOME、模拟的 `ssh` 和实际构建的客户端，禁用网络，覆盖预览、首次安装、升级、回滚、摘要和版本错误、冲突保护以及未确认的回执。[原生包验收](native-client.md)另测无 Python 目标、架构不匹配及跨格式回滚。

另外在无外部网卡的 Linux 虚拟机中启动 OpenSSH，使用临时普通账号和固定主机密钥，经本机回环完成 zipapp 安装、任务登记与改名、切换原生包、复验、按摘要回滚和重查标签。尚未验证异机网络、目标服务器登录环境和断线恢复。

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_deploy_client
```
