# Linux x86_64 与 ARM64 原生单文件客户端

这份可执行文件内含 Python 运行时，目标机无需预装 Python，也无需按项目安装依赖。先用 `uname -m` 选择与目标机一致的包，`x86_64` 对应 x86_64，`aarch64` 对应 ARM64。开发构建已在本机 Linux x86_64 和 Linux ARM64 全系统虚拟机中运行。ARM64 实机、其他发行版、musl、macOS 和 Windows 仍需单独验证。目标机需要兼容的系统动态加载器、glibc 等基础库。

## 第一次运行

从可信发布记录取得该构建的 SHA-256，将下载文件保存为 `./ft`。先比对完整摘要，一致后再赋予执行权限。

```sh
sha256sum ./ft
```

```sh
chmod u+x ./ft
./ft --version --json
./ft doctor .
./ft demo --local
./ft local list
./ft local tui --once
```

`doctor` 显示的是内置 Python 的版本。客户端启动时会在临时目录解包，正常退出时自动清理。若系统临时目录禁止执行程序，可在允许执行的私有文件系统上指定 `TMPDIR`。后台任务使用独立进程和解包目录，运行中不要删除其临时文件。

全屏模式使用系统终端类型信息，不能使用时可改为 `--once`。HTTPS 校验使用目标系统的证书信任配置。包里不含构建机的证书、SSH 配置或账户信息。对象存储 SDK 也未打包，依赖 boto3 的实传和签名功能需要另一个支持该 SDK 的客户端环境。可选的本地归档转换需要带隔离工具的 Python 环境。SSH 数据交付需要发送端的 OpenSSH 和接收端的 Python 环境，详见[远端文件交付](local-ssh.md)。[安装与回滚客户端](deploy-client.md)使用独立流程，原生包可安装到没有 Python 的同架构 Linux 目标。

## 构建一份新包

以下命令在仓库根目录执行。构建机需与目标架构一致，在 Linux x86_64 或 ARM64 上分别运行。准备可用的 CPython 及其共享库、`uv` 和常规 Linux 二进制工具。示例使用已安装的 Python 3.13，按需把 `python3.13` 改为可信解释器路径。准备依赖时可能访问 PyPI。构建脚本自身不会下载软件。

```sh
umask 077
work=$(mktemp -d)
export UV_CACHE_DIR="$work/uv-cache"
export PYINSTALLER_CONFIG_DIR="$work/pyi-cache"
uv --no-config --offline venv --python python3.13 --no-python-downloads "$work/venv"
uv --no-config pip install --python "$work/venv/bin/python" --only-binary :all: \
  --default-index https://pypi.org/simple 'pyinstaller==6.20.0'
"$work/venv/bin/python" -IB scripts/build-native-client.py --output "$work/ft"
```

脚本要求使用新的输出路径。它只把 `scripts/build-client.py` 白名单中的项目模块送入构建目录，逐项检查包里的项目模块和数据文件，拒绝打入 boto3 或 botocore。SSH 接收程序需读取自身源码，因此单独保留 `local_ssh.py`。版本自检在找不到系统 Python 的 PATH 下运行，通过后才创建指定输出并打印本次构建的 SHA-256。构建解释器和依赖可能影响包内容，重新构建后应核对新摘要。

## 禁网验收

在有 libseccomp 的 Linux 上执行。验收脚本使用隔离 HOME 和继承到子进程的内核禁网规则。它会运行指定的客户端，只传入刚构建或已核对的可信文件。实际任务会检查磁盘预留空间。

```sh
python3 -ISB tests/test_native_client.py --client "$work/ft"
```

如有另一份已核验的原生构建，可加 `--previous-client /path/to/older-ft` 验收两个原生构建之间的升级和回滚。常规测试只检查入口及构建保护，完整验收必须显式指定 `--client`。

在禁网的 Linux ARM64 虚拟机内完成原生构建，移走构建用的 Python 后验证安装、离线练习、改名、任务列表、看板、后台重试、状态轮询与独立复验。以两个同版本号、不同摘要的 ARM64 包互相切换，再按摘要回滚，复验原任务并核对标签。

在 Linux x86_64 本机已验证 ELF 类型、版本与帮助、128 MiB 合成文件后台复核、启动器退出后的任务查询、错误文件描述符拒绝、伪终端面板和 MCP 标准输入输出。使用模拟 SSH 验证无 Python 目标上的原生安装、错误架构拒绝、跨格式回滚和远端文件去重。另有[虚拟机中 OpenSSH 回环部署记录](deploy-client.md)。未验证异机网络、公网下载、对象存储服务、目标服务器兼容性或长时间运行。
