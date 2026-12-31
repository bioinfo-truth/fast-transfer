# 版本化运行包与首次VPS检查

## 2026-11-11：已获授权并完成稳定性运行包安装检查

用户明确允许安装检查及同步GitHub/Wiki。同一Goal已由用户恢复active。a6c75a1697fff73ce40e0ca53dfeb22bdd41b6aa已安装至VPS独立版本目录，归档SHA256 `0bd3a5fbfcefb4a2b6e2c4a6682c6b52ea2b9962e5f4d0c52fd05ea2d48cc2aa`。52个成员/51个载荷的摘要、权限、所有权和Python语法核对通过；7个CLI帮助、readback-only选项、通用合成任务创建与show恢复建议及数据库不变检查均在继承性内核禁网、临时HOME下通过。

首次合成任务在临时文件系统因可用空间不足5GiB而拒绝；没有绕过底线或重装，确认已安装目录后，在空间充足的另一现有文件系统创建新的独立临时测试通过。未改原任务，保留旧版、不切换常驻服务、不读取网盘凭据、不下载真实源、不上传网盘或创建分享。部署代码归档不等于新数据传输验收。

仓库证据 `docs/validation/stability-runtime-deployment-2026-11-11.json`。其中remote_published=false是生成安装结果时的快照；本次随后按授权同步发布文档，不修改原始安装证据。实际ENOSPC/OOM、认证自然到期和长期运行仍未验收；自动刷新不是现有能力。较早“待允许部署/发布”是当时状态，已被本条明确授权和安装结果更新；此前受阻来源/操作的限制不变。

2026-11-11。已将`2d83444a65fa35a23c9d789d9e799eb5c9914a48`的运行代码安装到VPS独立版本目录。没有覆盖历史实验、原样例、授权文件或原生客户端；没有切换常驻服务。以下是安装与无凭据检查证据，不是新文件真实上传验收。

## M1 候选版本的本机重建

在包含演练基线的完整检出中，按[中转发布说明](relay-operations.md)准备已核准的固定版本 SDK 编码器。用同一 SDK 提交 `472e4a1b111eac1d6307e38802f8fe7adf7e8c21` 的原始 LICENSE 执行下列命令。构建过程中不下载依赖，不安装服务。

```sh
set -eu
out="$(mktemp -d)/artifacts"
python3 -ISB scripts/check-m1-release.py --full --task-sdk-license "$SDK_LICENSE" "$out"
(cd "$out" && sha256sum --check SHA256SUMS)
```

默认中转包与操作员包仍然独立。提供 `--task-sdk-license` 才增加第三个 Task 运行包，包含百度上传和回读组件。构建器将 gzip 头中的时间固定为零。使用同一提交、同一解释器及压缩库、相同的编码器和许可证重建时，可对比两次的 `SHA256SUMS`。校验值只用于核对构建结果，不能代替签名或信任来源。

发布检查核对编码器和许可证摘要、归档成员、权限、版本、运行模块与清单。随后在独立临时目录用包内运行模块和编码器重复执行上传、回读、重试、进程中断、[本地清理与交付回执核对](operator-runbook.md#清理和交付前复核上传回执)测试。测试脚本与公开样例从干净检出复制，网络由内核限制。报告中的 `task.network_denied` 是重复执行的用例数，不能与首次禁网回归相加。已合并文件的恢复条件见[操作手册](operator-runbook.md#合并后只读恢复)。

### 可选的 4 GiB 分片恢复演练

在 Linux 上准备固定编码器和同一提交的 SDK 许可证。为临时文件选择有至少 15 GiB 空闲空间的磁盘目录。使用已检出的提交，测试不需要账号或凭据。

```sh
set -eu
umask 077
mkdir -p scratch
export TMPDIR="$(cd scratch && pwd -P)"
out="$(mktemp -d)/artifacts"
python3 -ISB scripts/check-m1-release.py --full --task-study --task-sdk-license "$SDK_LICENSE" "$out"
(cd "$out" && sha256sum --check SHA256SUMS)
python3 -ISB -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"]["boundary_study"])' "$out/verification.json"
```

只有显式传入 `--task-study` 才会运行。发布检查先解包并验证 Task 代码和编码器，再启动继承内核禁网限制的测试进程。临时目录含两份独立的 4 GiB 合成载荷，分别模拟客户端文件和服务端收件。演练从进程退出前保存的 1023 条分片确认记录恢复，检查末片、合并、损坏回读和只读复验。结果单列在 `task.boundary_study`，不计入 `task.network_denied`。详见[分片与磁盘验证说明](validation/m1-storage-integrity.md#4-gib-实字节分片与进程退出)。

## 早期运行包记录

`scripts/build-mvp-release.py`只从干净的已跟踪工作树打包运行模块、公开候选manifest、guard、已构建helper和SDK许可证，不复制工作目录、实验文件、认证配置或Go缓存。helper必须事先按固定SDK集成构建/检查；打包器本身不证明任意传入二进制来源，也不联网安装依赖。

```sh
python3 -I -S -B scripts/build-mvp-release.py \
  --helper /PRIVATE/ft-sdk-codec --sdk-license /PRIVATE/SDK-LICENSE \
  --output /PRIVATE/release-new.tar.gz
```

归档49个文件，其中release.json记录48个载荷文件的SHA256/权限及源码版本；helper静态Linux amd64二进制，500，其余600，SDK Apache-2.0许可证与上游提交说明随包保留。归档SHA256是本次构建产物身份，不是签名或可重复构建保证。

安装至新的本人0700版本目录，独占创建，不覆盖现有版本。安装前核对归档摘要，拒绝链接/非普通文件、重复成员、绝对路径与父目录跳转；逐文件核对摘要、权限、所有权，并编译检查Python语法。实际安装已完成这些检查。

## 使用

在实际私有安装目录，通过隔离Python入口调用，不依赖工作目录、PYTHONPATH或用户site配置：

```sh
/usr/bin/python3 -I -S -B /PRIVATE/RELEASE/launcher.py task --help
/usr/bin/python3 -I -S -B /PRIVATE/RELEASE/launcher.py task_upload --help
```

其余命令为task_handoff、task_cleanup、delivery、task_delivery、intake，具体参数见各说明。launcher设置umask077和禁用core dump，命令白名单；仍不等于完整文件系统沙箱。helper/guard继续逐次按运行包记录的摘要核验，Go编码进程禁网。实际账号操作仍需显式任务/账号/对象范围。

## VPS实际检查

- x86-64、Python3.13.5、libseccomp.so.2存在；检查时可用磁盘24,323,592,192字节。
- 48个载荷文件摘要/权限/所有权及Python语法通过，7个CLI帮助入口通过。
- 实际guard+helper生成目录请求和4MiB单片请求，单片字节核对通过；未发送这些请求。一次编码检查耗时0.3588秒，父进程峰值RSS48,512KiB，helper子进程峰值RSS29,244KiB。
- RSS为该次编码检查的进程级ru_maxrss，不能作为完整下载/上传任务峰值、进程合计峰值或性能承诺。真实HTTPS、源落盘、账号资格、读回和故障资源联合验收仍待做。
- 已建立一个独立公开蛋白FASTA候选任务，单文件上限1MiB、阶段pending；未下载载荷，未读取凭据、发百度请求或建云端对象。任务ID、具体安装/状态/认证路径只留私有操作记录。

准备命令的一次SSH连接关闭，随后只读确认未产生准备记录；改用任务锁与已有任务核对后完成准备，没有盲目重复上传或账号操作。现有任务保持pending，等待新文件明确范围。分享/领取由本人原生客户端执行，不由部署过程自动触发。

## 下一项待确认范围

候选`GCF_000005845.2_ASM584v2_protein.faa.gz`为902,395字节，官方MD5已随示例记录。此前已请求单文件范围；后续用户明确要求沿用既有令牌继续推进，现已完成该新任务上传/完整回读及本地清理、境内原生分享，本人已明确反馈提取并下载成功，确认收据已关联。无需再提供账号密码，详见`docs/protein-pilot-2026-11-11.md`。


后续63a9840版本已独立安装并核对，包含通用资源采样；没有改变原候选任务或执行账号操作。50归档文件/49载荷通过核验，具体采样数据与完整MVP缺口见[验收状态](mvp-acceptance-status.md)。2d83444继续保留作历史检查依据，不覆盖版本文件。


后续暂停功能运行包2772a7a已独立安装VPS：51个归档文件、50个载荷的摘要/权限/所有权及Python语法核对通过；补齐引用的BaiduPCS-Go许可证。7个CLI帮助入口和SIGUSR1置位/原处理器恢复检查在内核禁网下通过。保留旧63a9840版本，未启动服务、读取凭据或执行上传；现存48号片未知不变。安装和离线信号检查不等于实网分片恢复，证据见`docs/validation/pause-runtime-deployment-2026-11-11.json`。

## 2026-11-11：稳定性运行包本地准备完成

已从干净已跟踪版本a6c75a1697fff73ce40e0ca53dfeb22bdd41b6aa构建本地运行包；归档SHA256为 `0bd3a5fbfcefb4a2b6e2c4a6682c6b52ea2b9962e5f4d0c52fd05ea2d48cc2aa`。52个普通成员、51个载荷的名称/摘要/权限/所有权和Python语法通过。使用临时HOME、继承性内核禁网运行解包后7个CLI帮助，确认readback-only选项；通用合成manifest创建和show返回恢复建议且数据库字节不变，非法命令拒绝。

这是本地运行包冒烟检查，不是打包后完整上传验收或VPS部署证明。没有读取凭据、下载真实源、上传或分享。具体证据见仓库 `docs/validation/stability-release-local-2026-11-11.json`。

待确认的具体范围：将该包安装至既有VPS新独立目录，保留旧版、不切换服务，仅做无凭据禁网入口检查；另行确认是否允许同步GitHub/Wiki。已向本人提出选择，回复前不执行这些受既有明确限制的动作。安装代码归档不包含任何数据载荷、账户配置或私有任务收据，不改变此前受阻来源/操作限制。

## 2026-11-11：从实际运行包执行稳定性回归

以已安装版本相同归档（a6c75a1，SHA256 `0bd3a5fbfcefb4a2b6e2c4a6682c6b52ea2b9962e5f4d0c52fd05ea2d48cc2aa`）解包后，在继承性内核禁网和临时HOME中运行test_stability/test_task_recovery，共15项通过。加载的16个fast_transfer运行模块以及SDK helper/guard均核对来自归档，而非工作树；测试驱动来自已审核本地测试，未随运行包部署。

覆盖通用合成任务上传/完整回读、超时/限流/认证拒绝、确认片后空间下降、SQLite容量失败前的未知意图保留、只读恢复建议与重启防重复。补充的是本地解包版本故障回归，不是VPS完整上传测试或新增真实数据交付，未读取真实凭据或发送实网请求。归档无需重建或重装。证据见仓库 `docs/validation/packaged-stability-2026-11-11.json`。
