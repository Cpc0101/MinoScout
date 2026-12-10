# 打包与更新

Scout 的发布产物是**分层**的。改动打包、安装、更新逻辑前先读这里。

---

## 1. 为什么分层

实测一份 darwin-arm64 的冻结产物（`build/dist/mino-scout/`）：

| 层 | 内容 | 解压 | 占比 | 什么时候才会变 |
|---|---|---|---|---|
| **browser** | `ms-playwright/`：chromium 583M + chromium_headless_shell 196M + ffmpeg 2.5M | 780 MB | 77% | playwright 换 browser revision，几个月一次 |
| **runtime** | `mino-scout` 可执行 + `_internal/`：playwright driver 的 `node` 115M、Python 30M、PIL 11M、lxml 8.8M、numpy 6.9M、u2 5.8M… | 228 MB | 23% | `pyproject.toml` 依赖 / Python / 冻结配方变 |
| **app** | `app/mino_scout/**.py` 纯源码，25 个文件 | 0.2 MB | 0.02% | **每次发版** |

合并成一个 zip 是 **439 MB**，而每次发版真正变的那一层 zip 后只有 **90 KB**。
分层前，改一行代码也要让每个节点重下 439 MB。

## 2. app 层刻意不进 PYZ

这是整个方案的前提，也是最容易被无意破坏的地方。

PyInstaller 默认把应用代码编成字节码塞进可执行文件里的 PYZ 归档。那样的话「改一行代码」
的最小更新单位就是 9.2 MB 的可执行文件 —— 而它和 `_internal/` 是**同一次 build 的绑定
产物**（exe 里的 PKG TOC 引用 `_internal/` 下的具体文件名），不能单独换。

所以 `scripts/build_binary.py` 做了两件事：

1. 入口用 `importlib.import_module("mino_scout.cli")`，并加 `--exclude-module mino_scout`
2. 冻结后把 `mino_scout/` 源码拷进 `app/`，可执行文件按 `sys.executable` 的同级目录去找

**写成 `from mino_scout.cli import main` 会让整个包被拖回 PYZ，而 FrozenImporter 的优先级
高于文件系统 —— 外挂的 app 层会被无声忽略**，症状是改了代码却没生效。`build_binary.py`
的 `_assert_pkg_not_frozen()` 和 `scripts/verify_layer_mapping.py` 各守一道。

代价：mino_scout 退出了 PyInstaller 的分析范围，第三方与 stdlib 依赖都不会再被自动发现。
`scan_external_imports()` 用 ast 把 mino_scout 里所有外部 import 扒出来当 hiddenimports 顶上。
mino_scout 内没有动态 import（`importlib` / `__import__` 全仓零引用），所以 ast 扫描是完备的 ——
**新增动态 import 会打破这个前提**。

## 3. 层指纹

| 层 | 指纹 | 怎么算 |
|---|---|---|
| app | 版本号，如 `0.1.7` | `pyproject.toml` 的 `version` |
| runtime | `rt-<10 hex>` | sha256(依赖**声明** + Python 次版本 + `RUNTIME_ABI` + os/arch) |
| browser | `bw-<10 hex>` | sha256(`ms-playwright/` 下 revision 目录名排序后) |

runtime 指纹刻意用**依赖声明**而不是 `pip freeze` 的锁定版本：pyproject 用的是 `>=`，
任何传递依赖发新版都会让锁定表变化。若指纹跟着变，几乎每次发版 runtime 都"变了"，
app-only 更新就永远用不上，分层作废。声明集恰好回答了唯一要紧的问题 ——
**我这个 runtime 能不能满足那个 app**。

> 改了 `build_binary.py` 的 `COLLECT_ALL` / `EXTRA_HIDDEN` / `EXCLUDES` / 入口脚本，
> 要把 `scripts/layers.py` 的 `RUNTIME_ABI` +1。否则依赖声明没变、产物变了，
> 指纹却不动，客户端会误以为自己那份 runtime 还能配新 app。

browser 指纹取所有 revision 目录名而不只是 chromium 的 —— ffmpeg 有自己的 revision，
可以独立滚动。

## 4. 产物

`python scripts/pack_release.py --out dist --binary` 产出 4 个 zip：

| zip | 内容 | 用途 |
|---|---|---|
| `MinoScout-<ver>-<os>-<arch>.zip` | 三层齐全，439 MB | 全新安装。**名字刻意不变**，分层前的 Studio 只认这一个 |
| `MinoScout-app-<ver>-<os>-<arch>.zip` | 只有 app 层，90 KB | 只改了代码的更新 |
| `MinoScout-runtime-<rtkey>-<os>-<arch>.zip` | 只有 runtime 层，82 MB | 依赖 / Python / 冻结配方变了 |
| `MinoScout-browser-<bwkey>-<os>-<arch>.zip` | 只有 browser 层，357 MB | playwright 换 revision |

四者结构相同：根目录下 `layers.json` + `layers.txt` + 若干载荷目录（`runtime/` / `app/`
/ `browser/`）+ 安装脚本。层包只是少几个载荷目录，所以 **install 脚本只有一条代码路径**：
present 的层就装，不 present 的层原地不动。

CI 原生构建三个平台：`darwin-arm64`、`win32-x64`、`linux-x64`（`ubuntu-22.04`，要求
glibc ≥ 2.35）。Linux 的 browser 层只带 Chromium 二进制，目标机仍需发行版运行库：
`playwright install-deps chromium`（或对应的 apt/dnf 包）；缺库时 `playwright` 通道会以
`disconnected` 上报并给出原因。

层包是**增量**，不替代合并包 —— 全新安装本来就要全部字节，拆开只会多几次往返。
代价是每平台每次发布上传约两倍字节（合并包 + 三个层包）。

## 5. 安装布局

`bootstrap.sh`（macOS/Linux）和 `bootstrap.ps1`（Windows PowerShell）随 Release 同时发布，使用 manifest 的精确系统/架构条目，缺包或不支持的架构明确失败，不回退为其他架构。两种入口均在启动服务前合并配置，保留已有身份、长期凭证和其他设置；短期安装凭证只写入待绑定字段，注册确认后才替换长期凭证。Windows 配置只使用 `%USERPROFILE%\.mino\scout` 或显式 MINO_SCOUT_HOME，不探测 LOCALAPPDATA；计划任务明确使用同一配置目录。安装成功仅代表文件和服务完成，账号接入结果在 Workbench 查看。

```
$PREFIX/bin/
├── mino-scout          ← runtime 层
├── _internal/          ← runtime 层
├── app/mino_scout/     ← app 层
├── ms-playwright/      ← browser 层
└── layers.txt          ← 已装的三层指纹，<层> <指纹> 两列
```

**安装根刻意仍是 `$PREFIX/bin`**：Studio 的 `scoutBinCandidates()` 和 launchd plist
都硬编码了 `$PREFIX/bin/mino-scout` 与 `$PREFIX/bin/ms-playwright`，换根等于跨仓破坏。

层 → 目录的映射真源在 `scripts/layers.py` 的 `PAYLOAD_DIRS`，另有三份副本
（`install.sh`、`install.ps1`、冻结入口）—— bash / PowerShell / 冻结产物都没法 import 它。
修改时需同步检查四处映射。分层安装回归脚本只在本地使用，不随仓库或发布上传。

**install 脚本不再整体 `rm -rf $PREFIX/bin`。** 那一句会连 780 MB 浏览器一起删，
等于每次更新都重下重铺 —— 这是包体问题的一半。

进程内分层安装同时设置 `MINO_SCOUT_UPDATING=1` 和 `MINO_SCOUT_SKIP_SERVICE=1`，
兼容旧发布包并禁止每层安装停止或重启常驻服务。`install.sh` 的进程内更新分支也不安排
延迟 kickstart；需要重启时由上层更新流程在完整计划结束后处理。后台补装 Chromium
不重启 Scout，且已安装的 runtime 指纹匹配时只下载 browser 层。

browser 的已装指纹仅作下载优化：仍检查清单目录与 Chromium、headless shell、FFmpeg
关键文件是否存在、非空且具有执行权限，文件缺失时重新补装。此检查不代替完整文件校验。
进程重启只调度一次并等待旧 PID 退出；属于 launchd 的进程只请求其对应服务启动，
其他进程才直接拉起同一安装的 Scout，禁止同时直启与延迟强制 kickstart。
bootstrap 写入配置后交由安装器完成服务启动，安装结束不再额外 stop/restart。
普通 start 和安装器注册后的 kickstart 不使用 `-k`，已运行的服务不被再次终止；
服务启动成功后不再继续尝试其他启动命令。

## 6. 版本闸门

app 层的 `layers.txt` 带 `requires_runtime=<rtkey>`。只装 app 层时，install 脚本先比对
本机 `bin/layers.txt` 的 runtime 指纹，不一致就**在动任何文件之前**拒绝并退出非 0，
提示改用合并包。

没有这道闸门，"只更新脚本"迟早会更新出一个起不来的 Scout —— 新代码引用了本机 runtime
里没有的依赖，症状只是启动时一句 ImportError。

## 7. manifest

`scripts/write_manifest.py` 产出的 `manifest.json`：顶层字段（`url` / `sha256` /
`filename`）**一个不动**，仍指向合并包，分层前的 Studio 行为完全不变；新增的 `layers`
带每层的 `key` / `url` / `sha256` / `bytes`，新客户端拿本机 `bin/layers.txt` 逐层比对，
只下指纹不一致的层。`bytes` 用来在下载前告诉用户这次要下 90 KB 还是 439 MB。

## 8. 验证

```bash
python scripts/build_binary.py --check                         # 冻结 + 真跑一次 probe
```

CI 在三个平台原生冻结并各跑一次真实 probe：`darwin-arm64`、`win32-x64`、`linux-x64`。
Windows 保留安装器语法检查与无控制台窗口检查，macOS/Windows 保留 PC SDK 原生库加载检查。
mock、测试脚本及本地回归脚本（含 `scripts/check_layered_install.py`）由 `.gitignore` 屏蔽，
不作为 CI 的仓库文件依赖。

## 0.1.76 Windows 更新与运行身份

Windows 根据系统选择 `install.ps1`。当 Scout 仍在运行时，先下载并校验 SHA256，再由独立助手等待原进程退出后替换载荷，避免覆盖正在使用的 EXE / DLL。同一安装只允许一个待更新任务；`status.update` 展示 `awaiting_exit`、`installing`、`completed` 或 `failed`。安装失败保留备份和失败载荷，恢复受影响层，不修改 config、节点身份和凭据。

服务停止使用 PID 与创建时间绑定的协作请求，超时才终止同一进程；存活检查使用 psutil，Windows 不使用 POSIX `kill(pid, 0)`。冻结版本重启直接运行 `mino-scout.exe run`。计划任务按安装目录区分，以安装用户的 Interactive / Limited 身份启动；旧任务保留 XML 备份，权限不足时提示并使用当前用户 Startup。原 SYSTEM 任务不能无凭据转成另一用户。源码安装在 macOS / Windows 一并安装 Desktop extra。

0.1.75 的 Windows 进程可能仍有选择 install.sh 的旧逻辑；首次升级建议从 Workbench 为该电脑重新复制安装命令，在原登录用户的 PowerShell 执行，复用现有安装目录和身份。不要删除配置来升级。

本版本提升 runtime ABI 到 5，发布需包含对应 runtime，不能只手工替换 app。Windows CI 额外验证原生子进程协作停止以及安装器和延后更新助手的 PowerShell 语法。真实 GUI 输入、锁屏恢复与权限弹窗需要分别在 Mac / Windows 实机验收。


## V6 D1 固定版本维护

`mino-scout update --operation-id <id> --release-tag <tag> --build-id <build>` 只在节点已停止时受理；在线节点经 Nexus 门禁。
回退增加 `--rollback-of <原成功操作>`；状态 `update-status <id>`，中断人工恢复 `update-recover <id>`。
启动前预检用只读的 `mino-scout update-check`：读取当前 manifest、比较本机层指纹并输出 `update_available`、`current`、`latest`、`build_id` 与 `release_tag`。它不下载、不安装、不写配置；网络或 manifest 不可用时以非零退出，不能把未知状态当成已是最新。
恢复命令从 `updates/<id>/helper-bin/mino-scout` 运行，避免 bin 在切换中缺失。
CLI 恢复也须旧进程退出；不能通过删除锁文件清除维护状态。
保留配置和完整旧 bin，未添加自动清理；需预留当前 bin 两份及下载/暂存空间。
正式包须有 A 阶段 BUILD.json 和 schema1 manifest。manifest 生成器的 `--rollback-build-id`
只能列已经实测兼容的旧 build，默认空列表禁止自动更新，不能凭新字段自动宣称兼容。
首次 D1 基线仍用已有安装入口；不让不支持合同的旧 Scout 猜测执行新更新操作。


### D1 P0 收口（2026-10-17）

- 下载、清单、哈希或兼容检查在切换前失败时，助手验证原 bin 身份并重新启动旧版；只有旧版重新注册且运行 build 核验通过才记 `rolled_back`。保留原失败原因和暂存目录；启动或身份核验失败继续 `needs_operator`。这条路径仍有停机窗口，并非无停机预下载。
- 助手检查本次启动的 Scout PID/创建时间、注册时间、连接状态及进程加载的 build/source_commit。在线 Scout 若属于 launchd / systemd，先按子进程与服务主进程的真实祖先关系记录原托管方，更新后只由同一托管方启动，并检查新进程仍归它所有。systemd 更新助手在独立的 transient service 单元运行，不留在被停掉的执行单元内。新生成的 launchd 和 systemd 服务使用 `service-run`（有界日志）；已有 Linux 服务定义在下一次安装或服务启动修复时采用新定义，固定更新不覆盖服务定义。CLI 操作无需 Nexus 同名操作记录即可完成；`update-status` 本身仍只读。旧 sidecar、仅磁盘版本、未注册或不匹配 build 均不能确认成功。
- 发布 workflow_dispatch 增加 `rollback_evidence_json`，经环境变量传入 manifest 生成器，避免把输入拼入 shell。tag 自动发布默认无兼容声明。可选择已实测提交/tag 手动运行工作流，绑定该提交产物的 build_id；发布操作由发布负责人执行。
- 输入为 JSON 数组，每项包含 `build_id`（本次目标）、`previous_build_id`、`platforms`。每个平台项包含 `os`、`arch`、`update_passed: true`、`rollback_passed: true`、`config_preserved: true` 和 `evidence_url`（可审计的 HTTPS 实测报告）。必须覆盖本次全部发布平台，禁止重复平台、重复旧版、同版回退和目标不匹配。
- manifest 保留 `rollback_evidence` 并从有效记录生成 `rollback_build_ids`。原 `--rollback-build-id` 参数只能与证据列表一致，不能凭参数直接放行。空证据仍为 `automatic_rollback=false`。证据字段校验不代替真实演练；本次不预填任何兼容 build，也未发布正式包。


### D1 恢复路径补充（2026-10-17）

新版可执行文件不存在、无执行权限或启动后立即退出时，助手记录 startup_error 并进入保留旧层回退；只有确认子进程退出才允许替换安装。若进程无法停止，继续保留 needs_operator。
人工恢复和自动回退均先核验保留安装的 build/source_commit/clean 及可执行文件，再移动当前目录；旧包损坏不会先移走当前安装。第二次目录切换失败时立即恢复已保留旧层，再启动核验。
预检候选（含显式回退来源）同样检查 clean 身份。查询回执增加 phase、preparation_error、startup_error、recovery_error；助手刷新账本后再写状态，避免回退时丢失前一步诊断。
公开 manifest 生成器要求 dirty=false、validated=true、非空固定 build_id、合法且不重复的 OS/arch；兼容证据地址需有效 HTTPS 主机且不含用户名密码或空白。


## 当前安装根合同（2026-10-20）

正式默认根在各系统都是 `~/.mino/scout`，开发源码是 `~/.mino-dev/scout`。显式 `MINO_SCOUT_HOME`（开发为 `MINO_SCOUT_DEV_HOME`）是用户选择的安装根，不由旧文件存在与否推导。所有平台日志统一放 `<安装根>/logs`。

bootstrap、install、运行时必须选同一根；bootstrap/install 向子命令导出 MINO_SCOUT_HOME，launchd/systemd/Windows 启动器持久携带该根。删除 macOS MinoScout 及 Windows LOCALAPPDATA 的存在性回退，不自动复制、合并或读取旧目录凭据。自定义根的直接 CLI 调用需携带相同 MINO_SCOUT_HOME。

0.1.120 现场：安装输出落在 MinoScout，进程按 Mino/scout 读取，has_token=false，launchd last exit code=2。Workbench 的 0.1.119 是最后成功上报记录，并非 0.1.120 正在运行。源码修复后须重新发布包含两个 bootstrap/install 脚本的安装产物；仅更新 app 层不足以修复远程入口脚本。使用 Workbench 新安装命令向当前目录写入新接入凭证；旧目录不自动迁移。文件安装成功不等于节点接入成功。

## 更新元数据与产物保留（0.1.195 源码审计）

审计基线：`v0.1.195` = `45a478742cd50599fa9948fc5a34d2026631af0e`。
现场摘要只有“新进程 0.1.195、config.version 0.1.177、updates 20+ 目录”等线索，
没有原始回执；以下解释是源码可证明的路径，不是对现场写入者的认定，不使用 mtime 归因。

### config.json.version 不是运行版本

- `packaging/bootstrap.sh`（jq/Python 两分支）与 `bootstrap.ps1` 把所选 manifest
  版本写入此字段，**发生在安装脚本运行之前**；安装失败不能据此字段宣称成功。
- `tools/update/self_update.py:run_update` 在旧更新流程全部步骤返回后写版本；
  up-to-date 分支也会写。优先磁盘 app VERSION，同时保存层指纹。
  任一步异常会跳过末尾配置提交；磁盘可能已有部分新层，不能认为整计划原子回滚。
- `tools/update/fixed_update.py` 故意不写配置：准备 candidate，保留 previous-bin，
  rename 切换，启动独立子进程，以 PID/create_time、BUILD 身份和新注册回执确认成功。
  更新、失败恢复、自动/显式回滚都不把 config.version 当提交记录，也不重标其值。
- `tools/update/windows_update.py` 的旧延后助手同样不更新 config.version；
  `completed` 表示安装器执行完成，不等于固定更新合同的运行版本/注册核验。
- `config.save_config` 是通用整体保存器。注册接入（transport/node.py）、插件归属、
  configure、scout_id 生成及 lid 设置等可以重新落盘已有字典而保留旧 version。
  因而“14:25:30 文件被写过”完全不能证明 version 在那次更新或曾被同步。
- `service.collect_status` / `app_version.resolve_status_versions` 读取此字段，
  仅在磁盘与 app 层 semver 均不可读时回退使用（状态异常分支也回退）。
  正常运行上报用导入内存的 SCOUT_VERSION / 进程 BUILD，而不是 config.version。

所以 0.1.195 进程和 0.1.177 配置可由固定更新成功或旧 Windows 延后更新直接产生；
也可能是手工换 app、旧流程部分安装后失败、另一写者保存旧配置快照，或对比了不同根目录。
要认定现场路径，需同一实例的进程身份、配置路径、运行/磁盘 BUILD、operation.json、
状态与注册回执；当前未访问在线节点，不能在这些可能性中断言唯一原因。
无需为了“看起来一致”在注册时改写 version，那会把失败/回滚状态伪装成安装提交。

### 提交、失败与回滚

固定更新提交成功必须由 `_confirm_build` 核实对应子进程身份；只有 `succeeded` /
`rolled_back`（或独立助手根本未能启动的 `failed`）新回执才盖终态保留标记。
prepare 失败不修改 bin；切换失败尝试恢复原 bin；新版启动核验失败只有发布声明兼容
才允许自动回退；未能确认旧/新子进程退出或恢复注册失败保留 `needs_operator`。
这些状态与 helper 存活都阻止回收，不能用目录年龄替代状态。

### 所有权与保留边界

| 路径 | 本仓写者 | 策略 |
|---|---|---|
| updates/<operation_id> | fixed_update | 新写者盖 `mino-scout.fixed-update.v1` 标记；回收已终态、助手锁已释放的旧载荷 |
| updates/<uuid>/backup | 旧 windows_update | 无新所有权/完成标记，原样保护 |
| update-backups/<guid> | packaging/install.ps1 | 全脚本成功才盖 `mino-scout.install-ps1.v1` 标记；安装锁串行化回收 |
| backup / backups / skill-backups | 本仓未找到根目录写者 | 归属未核实，不迁移、不回收、不根据名字认领 |

固定更新在下一次通过安装身份检查的新提交时，持有 install.lock 执行回收。
保留当前 build 的所有操作、任何 rollback_of 引用、全部非终态、无标记旧操作，
并保留另外最近 **3** 个可回收操作的载荷，按终态回执时间排序而非 mtime。
删除仅限已知载荷名称；保留 operation.json 与 helper.lock，保持 operation_id 幂等性、
审计和原参数冲突检测；已回收的操作不再占载荷配额。helper 仍持锁时不删。
未知目录/条目、损坏引用、符号链接或 junction 使固定更新回收 fail closed。

Windows 安装器保留本次事务及最近 **3** 个成功备份；没有完成标记、失败/恢复中的事务、
链接/junction、未知内容不删。安装器自身的恢复只引用本次 BackupRoot，当前事务永不进入删除集。
固定更新不执行下载的安装脚本，其 previous-bin 不受这个 Windows 安装备份策略管理。

这是**可证明归属、终态且无引用的载荷有界**，不是强制总目录数/总磁盘字节上限：
未知历史目录、在途/回滚引用和小型幂等回执允许超过配额；不存在安全且同时删除未知数据的硬上限。
本改动不追溯认领现场 20+ 旧目录，因此没有证据证明它会直接清掉现场积压。

### 隔离验证与限制

开发仅在隔离 worktree；fixture 全部使用 TemporaryDirectory，没有运行节点、安装器主流程、
服务操作、实际目录删除、发布部署或 Hi3d 交互。

- `python3 -B /tmp/scout-retention-smoke.py`：实际通过；覆盖 13 个操作的旧载荷淘汰、
  当前 build、rollback_of、needs_operator、无标记历史、助手持锁、回执可读、未知目录、
  符号链接和 backup/backups/skill-backups 哨兵保护。
- `python3 -B /tmp/scout-version-commit-smoke.py`：实际通过；脏 BUILD 拒绝、
  更新成功与回滚成功的身份确认/终态标记，均保留 version=0.1.177 配置的原始字节。
- `python3 -B scripts/check_environment_boundaries.py`：实际通过环境/身份隔离检查。
- `python3 -B scripts/check_update_precedence.py`：实际通过；版本次序、旧更新降级/未知版本拒绝、
  同版本修复，拒绝发生于安装与配置写入之前。

- 临时便携 PowerShell 7.7.0（仅解包在 /tmp，非特权安装）执行
  `pwsh -NoProfile -File /tmp/scout-backup-retention-smoke.ps1`：实际通过；
  完整 install.ps1 AST 无语法错误；提取真实 Complete-Backups 函数在临时目录验证
  本次事务 + 3 个成功备份、未完成/未知内容保护、重复回收幂等。首次 fixture 因
  误用 PowerShell 只读 HOME 变量失败，更名为 fixtureHome 后重跑通过。

未验证：现场实例、真实 Windows 文件替换/服务注册与跨进程 PowerShell 锁、真实冻结包更新、
Nexus 在线注册、失败后的真实进程恢复。离线 fixture 不代表真机或正式业务测试通过。
