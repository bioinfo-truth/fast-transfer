# 用 Docker Compose 运行本地客户端

面向 Linux 和支持 Docker Compose v2 的 NAS。每次调用启动一个临时容器，客户端在前台执行，一条命令完成后退出。任务、结果和索引保留在指定的宿主机目录。默认配置关闭容器网络，只查看已登记的任务。镜像构建和首次获取 Python 基础镜像可能需要联网。

在无外部网卡的 Linux x86_64 虚拟机内，用 Docker 29.1.3 和 Compose 2.40.3 实测了非特权用户、只读根目录和跨容器复验。先用本地 CPython 3.13.15 运行时验证入口，另用预先取得的官方 `python:3.13-slim` 镜像从原始 Dockerfile 执行 Compose 构建。联网下载、真实 NAS 和断开连接仍待单独验证。

## 1. 准备客户端和存储

以下命令从仓库根目录运行。用实际操作者的普通账号执行。每次打开新终端请重新导出这三个变量。选择专用的绝对路径，确保目录均由该账号拥有，避免指向共享主目录、凭证目录或整个仓库。

```sh
export FT_UID="$(id -u)"
export FT_GID="$(id -g)"
export FT_WORKSPACE="$HOME/fast-transfer-data"
umask 077
mkdir -p "$FT_WORKSPACE/input" "$FT_WORKSPACE/jobs" "$FT_WORKSPACE/state"
# 从源码构建时执行下一行。使用已解压的客户端离线包时跳过。
python3 -ISB scripts/build-client.py --output deploy/client/image/fast-transfer
```

离线包已在该位置放置 `ft.pyz` 的副本。如已有同版本的受信任 Python zipapp，也可复制到 `deploy/client/image/fast-transfer`。入口通过 Python 加载该文件，不支持替换成 ELF 原生程序。升级时替换此文件并重新构建镜像。构建上下文限定为 `deploy/client/image`，其中的 [`.dockerignore`](image/.dockerignore) 只放行 Dockerfile、入口脚本和客户端包。[Docker 构建上下文说明](https://docs.docker.com/build/concepts/context/#dockerignore-files)

| 宿主机子目录 | 容器路径 | 权限及用途 |
| --- | --- | --- |
| `input` | `/input` | 只读。放入审核过的清单、策略和离线来源报告。 |
| `jobs` | `/jobs` | 可写，默认工作目录。每个任务的结果和私有记录都在这里。 |
| `state` | `/state` | 可写。保存用户索引及本地目录记录。保留私有权限。 |

[Compose 容器配置](https://docs.docker.com/reference/compose-file/container-spec/)按宿主 UID、GID 运行。入口拒绝 UID 或主 GID 为 0。三个挂载都要求已有宿主目录，容器根文件系统只读。若启用用户命名空间映射，请先核对目录所有权。任务所在文件系统需支持目录锁、原子改名与同卷硬链接。索引记录的是容器内的绝对路径，宿主机直接运行的 CLI 应使用单独的索引。

## 2. 检查配置并离线登记

下面的 `ft_compose` 是当前终端的辅助函数。用 [`config --quiet`](https://docs.docker.com/reference/cli/docker/compose/config/) 可以只验证配置。只有明确执行构建和运行命令才需要本机 Docker 引擎权限。

```sh
ft_compose() {
  docker compose --env-file /dev/null -f deploy/client/compose.yaml "$@"
}
ft_compose config --quiet
ft_compose build ft
ft_offline() {
  ft_compose run --rm --pull never --no-deps -T ft "$@"
}
ft_offline doctor . --json
ft_offline local list --json
```

把审核过的 JSON 清单放在 `$FT_WORKSPACE/input/manifest.json`，选择尚不存在的任务目录。下列操作都不会启动数据下载。

```sh
ft_offline check /input/manifest.json --json
ft_offline local submit /input/manifest.json -o batch --json
ft_offline local status batch --json
```

还可用 `plan /input/manifest.json` 预览，或用 `get /input/manifest.json -o another-batch --submit-only` 登记另一任务。实时解析 ENA 编号需要联网。已有 ENA JSON 报告时，可将报告放入输入目录并使用 `--ena-report /input/report.json`。

## 3. 确认来源和费用后单次联网

确认允许本机直连清单中的公开 HTTPS 来源，再显式叠加 [compose.download.yaml](compose.download.yaml)。该文件开启桥接网络，并允许当前命令联网。单独加载这个文件无法启动服务。

```sh
docker compose --env-file /dev/null \
  -f deploy/client/compose.yaml -f deploy/client/compose.download.yaml \
  run --rm --pull never --no-deps -T ft local run batch --json
```

[Compose run](https://docs.docker.com/reference/cli/docker/compose/run/) 会把命令行参数交给镜像入口。请保持客户端在前台。容器退出会结束其中的子进程，因此这里拒绝 `-b`、`--background`、交互式任务面板和 MCP 后台下载工具。若独立客户端的帮助示例包含 `-b`，在容器里请去掉它。需要面板快照时使用 `local tui --once`。私有订单与云端交付不在此镜像入口的可用范围内。

可在另一终端用同一配置观察、暂停或取消任务。也可以用 `@ID` 替换 `batch`。取消是终态。

```sh
ft_offline local status batch --watch --json
ft_offline local verify batch --json
```

运行时可用 `ft_offline local pause batch` 请求暂停。出现 `paused` 或 `interrupted` 后，在联网命令中把 `local run` 改为 `local resume`。发生文件冲突时先核对原文件，再用 `local retry`。停止容器后请先查状态，避免重复创建任务。验收时检查 `state=complete` 和核验字节数。详见[本地任务](../../docs/local-jobs.md)及[复核报告](../../docs/local-report.md)。

## 验收已经构建的本地镜像

获得 Docker 引擎使用授权后，从仓库或离线包根目录以普通用户运行。使用已核对的 `fast-transfer-client:local` 镜像和本机 Unix 套接字。rootless Docker 请追加 `--socket` 和实际绝对路径。临时目录需要能被引擎按原路径挂载，并满足任务磁盘预留。

```sh
python3 -ISB tests/support/check_client_compose.py
```

此命令创建独立的临时工作区和 Compose 项目，启动 7 个一次性禁网容器。它会分别运行短练习、保留任务、改名、列表查询、两次拒绝检查及最终复验。成功时返回 `status=passed` 和镜像 ID。不会复用已有任务目录、拉取镜像或清理其他项目。客户端传入 `--pull never`，执行前仍需确认本地镜像可信。

## 离线回归

```sh
env -i PATH=/usr/bin:/bin /usr/bin/python3 -ISB tests/support/run_workflow_isolated.py test_client_compose
```

测试只调用 `docker compose config` 解析配置，使用独立 HOME 和不存在的引擎套接字。其余检查在宿主机临时目录运行镜像入口和真实客户端包，以合成文件验证登记、跨进程查询、前台复核和拒绝后台执行。没有 Compose 插件时跳过配置解析项。
