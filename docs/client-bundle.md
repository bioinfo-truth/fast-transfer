# 制作 Linux 客户端离线部署包

适用于已完成本机构建和试运行的开发候选。每种架构一份压缩包。需要 Linux、Python 3.10+、Git、干净的受信任源码检出，以及用同一提交构建的[原生单文件](native-client.md)。打包机不会运行输入的 ELF。构建者负责核对构建记录、架构和版本。脚本不会鉴定原生程序来自哪份源码。

## 给使用者

先从可信交付记录取得压缩包的完整 SHA-256。核对后解压到新目录，进入其中的 `fast-transfer-linux-架构-提交` 目录。执行以下命令即可离线试用。

```sh
sha256sum -c SHA256SUMS
./ft --version
./ft demo --local
```

`ft` 是本架构的原生程序，`ft.pyz` 是可在支持的 Linux 和 Python 环境中执行的版本。无需安装就能使用。运行 `sh scripts/install-client.sh --client ./ft` 可预览固定入口，切换时从可信记录另取原生文件摘要和版本号，详见[安装与回滚](install-client.md)。

包内 `README.md` 给出中文用法。`BUILD.json` 记录打包时的源码提交、版本、架构以及两个客户端的摘要。`SHA256SUMS` 可核对解压内容，不能单独证明发布者身份。容器目录中的客户端固定使用 Python 版本，详见[容器入口](../deploy/client/README.md)。

## 给维护者

用可信构建记录中的摘要和本次使用的许可文件替换以下环境变量。`PYTHON_LICENSE` 通常指向构建解释器 `lib/python3.x/LICENSE.txt`，`PYINSTALLER_LICENSE` 指向该版本 `pyinstaller-*.dist-info/licenses/COPYING.txt`。在仓库根目录执行。

```sh
umask 077
python3 -ISB scripts/bundle-client.py \
  --native "$NATIVE_CLIENT" --sha256 "$TRUSTED_SHA256" \
  --python-license "$PYTHON_LICENSE" --pyinstaller-license "$PYINSTALLER_LICENSE" \
  --output ./ft-client.tar.gz
```

脚本拒绝不匹配的摘要、未知架构、符号链接输入与已存在的输出路径。输出目录必须已存在并支持硬链接。只打入指定的程序、安装工具、操作说明、容器文件、验收脚本和两份许可说明。相同环境、同一输入可重复打包。原生编译结果需要单独记录摘要。公开发布时仍需核对全部捆绑依赖、发布签名和版本授权。

建议在临时 HOME 内测试解压、短练习、原任务复验和回滚。容器与外部服务分别验收。没有真实交付证据时只记录已通过的本机检查。
