# 用例编写、执行与汇报：三端方案

状态：Scout 侧已实现；Nexus 侧见 [AUTHORING_NEXUS_HANDOFF.md](AUTHORING_NEXUS_HANDOFF.md)  
日期：2026-11-04  
agent 技能在兄弟仓库 `../mino`（`skills/`），本文是它们背后的设计。

---

## 0. 结论

| 事项 | 结论 |
|---|---|
| 分工 | Nexus 管用例、设备、账号、任务、会话，**只触发任务**；Scout 自己拉脚本仓库、执行、取证；agent 负责写、跑、汇报 |
| 技能 | 五个，每个只做一件事：`overview` / `repo-config` / `write-test-cases` / `check-test-cases` / `run-test-cases` |
| 本机仓库 | agent 自己用 git；Scout 不提供 workspace 工具 |
| 用例写法 | `app = case.init(case.config.KEY)`；设备动作在 `app` 上；`case.scout` / `case.nexus` 免实例化 |
| 步骤事件即报告 | `case.nexus.do("具体做什么")`，标题写入会话，Workbench 展示；agent 不另写报告 |
| 应用与环境 | 仓库根 `config.yaml`（`apps`，可按 `envs` 分环境）是唯一真源，由 Scout 读取；Workbench 对应字段只读 |
| 应用清单同步 | Nexus 不读仓库；agent 改了 `config.yaml` 并 push 后调 MCP `repo_apps_sync`，Nexus 存清单，Workbench 只读展示，`repo_apps_get` 读取 |
| 自检 | `mino-scout check <repo>` 只给提示；**执行时 Scout 不做任何预检** |
| 设备层兜底 | `app.exec()`，即各渠道已有的 `exec_script` |
| 协议 | `script.run` 不再带 `files`，改带 `repo_url` / `branch` / `revision`；`device_hint` 只有 `env`、`app_id` 和设备标识 |

---

## 1. 职责

| 层 | 负责 | 不负责 |
|---|---|---|
| Nexus | 用例、项目仓库地址、设备与账号及占用状态、任务、会话、事件；触发任务并下发仓库地址 / 提交 / 环境 / 设备 | 拉取或打包脚本仓库、读 `config.yaml`、保存 Git 令牌、执行脚本 |
| Scout | 用本机 git 拉取脚本仓库、读 `config.yaml`、执行、取证、`Case`/`App` 运行时、`mino-scout check` | 选用例、分配账号、决定设备是否空闲、保存业务数据 |
| agent | 读技能、调 Nexus 工具、用 git、写脚本与配置、自检、汇报 | 绕过 Scout 操作设备 |
| Workbench | 展示项目、用例、会话、证据 | 执行、写脚本 |

两处本机 git：agent 在自己的电脑 clone 项目远端写文件；Scout 在设备所在电脑用本机 git 凭据拉同一远端运行。Nexus 不接触仓库内容，私有仓库的权限由各自电脑的 git 凭据决定。

CLAUDE.md 边界：Scout 不碰数据库、不调 Nexus 内部、不读能力目录（`pages/` 与 `config.yaml` 是用例仓库数据，不是 `plugins/**.yaml`）、不写单测（`check` 是命令不是测试）。

---

## 2. 脚本仓库

| 路径 | 放什么 |
|---|---|
| `config.yaml` | 被测应用清单：key、平台；应用身份（package / bundle id / URL）为 app 级默认，`envs.<env>` 只覆盖真实差异 |
| `pages/<APP_KEY>/<page>.yaml` | 页面、锚点、控件、各渠道 locator；一个应用一个目录 |
| `tests/<需求ID>/<case_id>.py` | 用例 `run(case)` |
| `flows/` | 业务流程，函数接收 `app`，可复用 |
| `scripts/` | 纯逻辑辅助，不碰设备 |
| `pretest.py` / `posttest.py` | 项目级钩子 |

`flows/` 与 `scripts/` 的边界由技能说明，运行时不强制。参照：Maestro 的 `runFlow`（编排设备步骤）与 `runScript`（外部纯逻辑）；Robot Framework 的 resource 文件（高层关键字）与 Python library（底层实现）。

`config.yaml`：

```yaml
apps:
  camera:
    platform: android
    package: com.example.a          # 默认身份，所有环境继承
    fixtures:
      locale: zh-CN                # app 级默认值
    envs:
      test:
        package: com.example.a.test # 只有该环境确实不同才覆盖
        fixtures: {locale: en}
  camera_ios:
    platform: ios
    bundle_id: com.example.a
```

缺 `envs.<env>` 块不是错误：身份和 fixtures 直接继承 app 级。只有环境真实不同时才写覆盖字段。

脚本仓认 **key**（`camera`），不要求也不依赖 `app_id` / `project_id`。环境名与 Nexus 项目环境一致。Scout 在拉下来的仓库根读它；`device_hint["env"]` 选中 `envs.<env>` 覆盖层，再与 app 级合并，`device_hint["app_key"]`（由 Nexus 按清单回填）对应当前应用 key；`app_id` 仍可能下发，仅作兼容。缺文件、缺应用，或平台必需身份（web 的 url、android 的 package、ios 的 bundle_id）缺失 → `config_missing`；缺 `envs.<env>` 块本身会继承 app 级，不是错误。账号由 Nexus 号池经 `case.nexus.account()` 租用；登录方式、验证码策略、Gmail 收件箱和手机号/Gmail 别名序号放在 Nexus 项目环境配置中，不写脚本仓。号池无匹配账号时 Nexus 自动新增；取码见 `case.scout.otp`。`otp.code` 仅为旧仓库兼容。

---

## 3. 用例运行时（Scout）

`Case` 只有 `config`、`env`、`init`、`scout`、`nexus`。

| 对象 | 内容 |
|---|---|
| `app`（`case.init` 返回） | 启停、点击输入、滑动拖拽、按键、剪贴板、截图、界面树、`on_page`、`vlm`/`vlm_frame`/`sample`、`exec`，以及按渠道的专有方法 |
| `case.scout` | `wait` `otp_request(account)` `otp(account, request=...)` `llm` |
| `case.nexus` | `prep` `do` `check`（文字标题）、`account` `note` `fail` |

- 每条 `tool/result` 带 `app`（应用 key）；`exec` 另带 `script_sha256`、`script_length`；
- `pages` 按 `(APP_KEY, page_key)` 隔离；
- 执行器事件与实例方法一一对应，各渠道不支持的方法返回 `declined`；
- 写错 `case.xxx` / `app.xxx`，运行时报错带文件行号、相近名字和可用列表；
- `tap_xy` / `drag` 为视觉方案开放；视觉模型目前只返回文字和 `passed`，**不返回坐标**，“用视觉找位置再点”尚未打通；
- `install` / `uninstall` / `kill` / `read_data` / `set_ime` 按映射全部开放。

### 步骤标题

Scout 对 `do("标题")` 回调传 `title`（传整数时仍传 `number`）。Nexus 以前只认 `number`：它用编号去用例的解析步骤里找原文，写进 `node/enter`，找不到就 `script_step_missing`。标题模式下没有原文可对，Nexus 用递增序号作 `n`，文本取标题。**代价：不再校验“步骤号是否存在于用例原文”，`do` 与 `check` 也不再按同一编号配对。**

一条原文可以拆成多个标题，序号写成 `2-1`、`2-2`。没有前置动作时也写一条 `prep`，标题说明为什么不做，块里可以没有动作。这条标题同样进入 `node/enter`。

---

## 4. 自检与执行

执行路径上**没有预检**：脚本写什么都会跑，唯一保留的是运行时的设备库 import 拦截。

`mino-scout check [目录]`（`runtime/script_check.py`）只读源码，每行 `文件:行号: [类型] 说明`。检查错误退出码 1，只有 warning 时不失败。它同时承载语法、原文映射与 `case_isolation` 仓库策略检查，不另设外部检查器。检查：

| 类型 | 内容 |
|---|---|
| `forbidden` | 设备库、`subprocess`、线程 / 进程 / asyncio、`exec`/`eval`/`os.system`、`if platform` |
| `reuse` | `time.sleep`、`imaplib`/`poplib`、`openai`/`anthropic`（Scout 已有对应能力） |
| `case_attr` / `case_init` / `step_title` | 旧写法、`case.init` 参数、步骤没标题 |
| `prep_missing` / `prep_reason` | `tests/` 下的用例没有 `prep`；标题只写了「无」 |
| `config_*` / `page_layout` | `config.yaml` 缺失或格式、脚本引用了不存在的应用、页面文件位置 |
| `case_isolation` | 一条用例必须由一个文件直接承载业务；禁止 wrapper 转交集中 handler、按用例编号分派、共享 `flows/`/`scripts` 接收整个 `case` 或写 Nexus 事件与业务断言 |

它不检查方法名（变量名不固定），也不能保证脚本能跑通。

**已知风险**：执行时不拦截后，`threading` 或死循环会让脚本挂住。超时只在每次 `app.*`/`case.*` 调用时检查，全局 `_RUN_LOCK` 串行所有脚本，挂住的脚本会让该节点后续脚本全部排队。根治办法是把用户脚本放进子进程并在超时时 kill，本方案不做，是否做取决于线上是否出现。

---

## 4.1 跨环境复用预检：`mino-scout reuse-plan`

一套脚本跑所有环境，环境差异只在 `config.yaml`。换环境前先跑复用预检，它在租设备、下发 `script.run` 之前就返回 blocker，不会再出现挂机两小时后才发现跑的和测试环境差一大截。

```
mino-scout reuse-plan --env pre --requirement <REQ> --source-receipt <read.json> [--scope smoke --select C1,C2]
```

它只读 `config.yaml`、回执 JSON 和 AST，不读飞书、不碰设备。返回 `ok` / `blockers` / `questions` / `next_action`（`provide_source` / `ask_user` / `fix_config` / `fix_script` / `run`）。

检查项：

| code | 含义 |
|---|---|
| `source_scope_unverified` | 没给 `--source-receipt`；脚本条数和表格行数不能证明范围。`next_action=provide_source`，不算通过 |
| `source_cases_unimplemented` | 权威全集（回执 `units`）里有用例没有脚本；`45 of 80` 会直接列出缺的 35 条，full 范围不放行 |
| `source_cases_not_in_source` | 脚本声明的 `case_id` 不在权威全集里 |
| `source_range_too_small` | `CASE_SOURCE.range` 的行数装不下权威全集，应放宽 range 而不是缩范围 |
| `source_selection_required` / `_outside_source` / `_unimplemented` | smoke 必须显式 `--select`；选中项必须在全集里且有脚本，不能拿 31 条当 80 条 |
| `source_receipt_requirement_mismatch` / `_sheet_mismatch` | 回执不是这个需求 / 这张表 |
| `identity_missing` | 平台必需身份（web `url`、android `package`、ios `bundle_id`）缺失；`ask_user` + 精确的 `apps.<key>.envs.<env>.<field>` |
| `fixture_missing` | 目标环境解析不到某个 fixture，含经 `flows/` helper 间接取的值；`ask_user` + `apps.<key>.envs.<env>.fixtures.<name>`，并列出用到它的脚本 |
| `fixture_dynamic` | fixture 名静态不可确定，必须改成字面量或登记 |
| `requirement_env_fork` / `env_branch` | 脚本被复制到别目录或按环境名分支，违规 |

**唯一用例源**：权威范围和哈希只认 `case_source_read` 回执（`read_id` / `content_hash` / `units`）。`CASE_SOURCE.content_sha256` 是飞书原始表哈希，跟 Nexus 的 digest 不是同一个域，`reuse-plan` 不会拿它冒充权威哈希。没有回执就给 `provide_source`，让 agent 去读原文，而不是拿现状当全集。

**身份继承**：应用身份和 fixtures 默认取 app 级；`envs.<env>` 只写真实差异。缺 `envs.<env>` 块本身不是错误，直接继承。缺的账号、权限、fixture 值由 blocker 转成 `ask_user` 的中文问题 —— 不猜、不回落到其它环境、不静默用 test 的值。

---

## 5. 执行

1. agent push 后 `case_run(case_id, sn, revision=<sha>)`（`revision` 可省，省略取分支最新）；
2. Nexus 准入（设备、账号、租约）后，向设备所在 Scout 下发 `script.run`：`repo_url`（去内嵌凭据）、`branch`、`revision`、`script_path`（可空）、设备 `sn`，`device_hint` 带 `env`、`app_id` 和设备标识；
3. Scout 用本机 git 拉取（缓存 bare 仓库 + `git archive` 出干净副本），在 `tests/**/<case_id>.py` 里找脚本，读 `config.yaml`，执行，并写一条 `checkout` 证据记录实际提交；
4. 取不到：`repo_unavailable`（检查本机 git 凭据）、`revision_missing`（确认已 push，不回退分支最新）、`script_missing` / `script_ambiguous`、`config_missing`（缺文件/应用/平台必需身份；缺 env 块会继承，不报错）。

任务级状态不新增值：`declined` / `skipped` 聚合为 `fail`，`cases[].status` 保留这两个值。Nexus 不保存 Git 令牌。

**选设备**：设备的在线、占用、能否立即使用由 Nexus 的设备列表给出（见 `run-test-cases`），Scout 不自己判断设备是否被别的任务占用，也不自己选设备。

---

## 5.1 应用清单同步

Nexus 不读脚本仓库（可能是私有的），所以“这个项目的仓库能跑哪些应用”由 agent 告知：

- `repo_apps_sync(project_id, revision, branch, apps)`：差异更新：`apps` 只带本次新增或修改的应用（按 key 整项替换），`remove` 带删除的 key，其余保留；校验 key 格式、platform、只允许 `package` / `bundle_id` / `url` 与 `envs`；**不要传 `otp` / 密码**；`app_id` 可省略，Nexus 按 key 对齐或自动创建应用并回填；
- `repo_apps_get(project_id)`；
- Nexus 存 `project_repo_apps`（revision、branch、apps、同步人、时间），Workbench 的“脚本仓库应用”只读展示；
- 约定写在技能里：改了 `config.yaml` → push → 同步 → `repo_apps_get` 核对 revision；
- 执行时仍以 Scout 拉到的仓库为准，清单只用于展示和选应用，所以最坏情况是展示过期，不会跑错应用。

## 6. 未做 / 待定

- **清单 key 与 Nexus 应用的对应（已定：脚本仓优先）**：`config.yaml` 只写 key + 身份；`repo_apps_sync` 负责 key↔`app_id`；`case_run` 仍用 Nexus `app_id`，下发时附带 `app_key`；
- `device_list` 的兼容判断仍按 Nexus 原有的应用和渠道环境，与清单无关；

- 视觉返回坐标（`app.vlm_point`）；
- 多设备 / 多渠道在同一用例（需要 `case_run` 按应用绑定设备、`script.run` 增 `targets`，是协议变更）；
- 脚本子进程隔离与强杀；
- Workbench：项目配置里包名 / URL 改只读；`cases[].status` 新值展示；
- 存量老脚本（`case.tap` 写法）需迁移。

## 多账号租用

同一脚本可以按用途定义任意数量的账号 slot；实际数量由项目资源和准入约束决定，不再要求一条用例只能租一个账号：

```python
buyer = case.nexus.account(slot="buyer", app_id="APP_SHOP", platform="web")
admin = case.nexus.account(slot="admin", app_id="APP_OPS", platform="web")
mobile = case.nexus.account(slot="mobile_user", app_id="APP_SHOP", platform="android")
code = case.scout.otp_mail(slot="buyer")
```

`slot` 是幂等键，同一 slot 重复调用返回同一份有效租约；不同 slot 可跨应用、跨平台，并使用各自的 app/env/surface 登录与 OTP 策略。无参兼容 `slot="default"`。`otp_mail(slot=...)` 只使用该 slot 已租账号，不会隐式租号。同一 slot 改变 `app_id` / `platform` 返回 `account_slot_scope_mismatch`；租约失效返回 `resource_account_missing`，不得静默换号。跨项目应用和不支持平台阻塞。`picked_account` / `resource_lease` 只是旧兼容视图；新脚本按 slot 保存并使用返回账号。

## 动态邮箱验证码的请求关联

本版本动态邮箱取码必须在产品发码前建立请求，不再通过整个用例开始时间回捞邮件。用现有 Scout 页面控件操作发码：

```python
account = case.nexus.account()
request = case.scout.otp_request(account)
# 此处执行已有的 app 页面控件操作，发送验证码。
code = case.scout.otp(account, request=request)
# 将 code 交给已有的输入控件；不要写日志。
```

`otp_request` 只读邮箱 UIDVALIDITY/UIDNEXT，不发送验证码。请求绑定当前执行、账号、收件邮箱及策略，90 秒内一次取码（含有界重连）；重新发码前重新准备。请求不可跨整例重跑、reset 或 Scout 重启使用。没有请求、已消费、过期、跨账号、收件邮箱或策略变化均 blocked；邮箱代际变化要求重新准备。固定验证码允许原 `otp(account)` 写法，`otp_request(account)` 对固定码返回 None 且不访问邮箱。

旧 `otp_mail` 写法也必须先调用 `otp_request()`，再在发码后调用 `otp_mail(request=request)`；需要已有明确收件人。无参 `otp_mail()` 只在当前执行完全没有 slot 账号时保留旧节点邮箱兼容路径；已有其他 slot 但 default 未租时返回 `resource_account_missing`，不得借用 `picked_account` 或最近租约。接口返回前统一登记验证码脱敏。准备之前已存在但未消费的旧邮件被排除；准备后延迟到达的上一次邮件仍需产品请求标识才能与本次发码严格区分。

### 显式账号与槽位

`case.nexus.account(account_id="acc...", slot="buyer", app_id="APP_SHOP", platform="web")` 将指定身份与 all/prefer 条件一起校验，不绕过归属、环境、健康或占用。固定 inputs.account_id、显式参数和 id eq 必须一致；不一致返回 account_identity_mismatch。同一 slot 是持久幂等身份，已绑定另一个账号返回 account_slot_already_bound；换号先核验原租约释放或使用独立 slot。

slot 属于执行 session，不在每个 debug fragment 后清空。同一 session 的下一片段可重复取得原账号，也可使用另一个具名 slot；不是自动换当前登录身份。Web 调试会话在启动就绪或片段结束后连续空闲 30 分钟会关闭（`debug_idle_timeout`）；排队或执行中的片段不受此限制。关闭后需新开会话继续，历史记录保留，未知写入不会自动解除隔离：

```python
# 在同一 debug session 的两个片段中，显式账号 ID 来自已核验的号池。
free = case.nexus.account(account_id=free_account_id, slot="free")
winner = case.nexus.account(account_id=winner_account_id, slot="winner")
free_again = case.nexus.account(account_id=free_account_id, slot="free")
```

返回账号与浏览器当前登录身份分别核验。冲突附脱敏 holder_account_id/holder_slot/run/session/scope、retryable=false、automatic_release_allowed=false 和官方恢复说明；禁止猜 reset/release 或自动释放其他资源。reset 只重置场景，不释放租约。需要结束会话时使用 debug_case_close 并核验原 Scout 停止及 Nexus 资源结算。

## 辅助探针与邮箱能力边界

无原文映射的取证模块放 `probes/` 等非 tests 路径，并明确 `RUN_PURPOSE = "probe"`、有效 MODEL_POLICY。静态安全检查仍执行；tests/ 下的 probe 或已知无断言的业务 run 拒绝准入。探针可以记录事实，不能充当一个 case_id 的完整用例。debug 结果分别携带 debug completed/evidence/assertions 信号，formal_case_verdict=null，正式完成及写回计数为0。inline code 不是绕过 script_path 准入的正式执行替代品。

Gmail 实际能力、参数范围、权限和未支持项由 plugin_status.capabilities 返回，见 [邮箱能力](mail-capabilities.md)。取到 OTP 不证明登录、邮件标题/发件人/正文断言或开奖流程通过。
