# ARCHITECTURE — MinoScout

## 1. 在整体里的位置

```
┌──────────┐   HTTP :10104   ┌───────────────────────┐   WS /node   ┌──────────────────┐
│ Electron │ ──────────────► │      MinoNexus        │ ◄──────────  │    MinoScout     │
│    UI    │ ◄── WS 推送 ──── │  大脑：循环 / LLM /    │   (Scout     │  手脚：设备操作   │
└──────────┘                 │  能力目录 / 数据库     │    主动连)    └────────┬─────────┘
                             └───────────────────────┘                       │
                                                              adb / WDA / Playwright / macOS·Windows
                                                                             │
                                                                    ┌────────▼─────────┐
                                                                    │  Android / iOS   │
                                                                    │  / 浏览器        │
                                                                    └──────────────────┘
```

**UI 只跟 Nexus 说话。** Scout 不对 UI 暴露任何接口。

### 原生 provider 执行退役（2026-12-04 工作树）

Lark/Meegle/Figma 的连接、授权、命令与资料读写由 Agent 官方原生工具负责。Scout 已移除 cli_bridge/cli_attachments/cli_knowledge、feishu_auth、figma 实现及 provider 目录项；不再安装、配置或执行这些 provider。plugin service 保留 Webhook、Gmail 与用例 API 等独立能力，不能把 provider 退役说成所有插件退役。

`node.source_read` 只声明 csv/xlsx/case_api/complete_snapshot，旧 kind=sheets 返回 source_agent_native_required；Nexus 通过 source_deliver 接收完整原始表、版本和清单，通过 quality_document_save 接收设计正文，通过 source_write_receipt 保存原生写/读回报告。资料/回执不是实际目标 UI 证据，完整断言和记录仍须由 Scout 执行。

历史 provider 凭据不自动迁移、不擦除，也不因旧 enabled/configured 变为当前可执行。配置导出/导入不再携带退役 provider 或飞书 application_config。渠道程序 chromium/adb.keyboard/appium、目标执行与本机模型/验证码路径不在此次退役范围。

**冻结来源加载**：runtime/script_source.py 已移除 read_sheets/provider 依赖，范围校验在模块内保留。正式执行的旧 feishu_sheet 字面量只解析来源身份，原文取 execution_contract.source_text；新 native_snapshot 字面量携带来源收据、完整源摘要及逐例原文/哈希。debug 从本次捕获的脚本字节解析字面量，formal 校验 source_read_id/source_content_hash 与原文/source_text_hash，不重新读取 provider。无正式契约的旧 feishu_sheet debug 明确返回 source_agent_native_snapshot_required。来源模块AST、formal/debug、捕获字节、legacy固定契约及receipt/hash/text拒绝回归通过，provider IO=0；执行通道仍为合成fixture，结果见 [CASE_SOURCE](CASE_SOURCE.md)。

### Meego 缺陷直发退役，Jira 保留

runtime/defect_writeback.py 的 Meego HTTP publisher（认证、查询/创建、评论、附件）已移除，执行器 `_PROVIDERS` 只保留 Jira。enqueue_attempt 不再为历史 Meego enabled 配置生成新任务；新增/修改 Meego profile 校验返回 defect_agent_native_required。无关配置保存兼容旧 profile，不重写其凭据。

旧 DefectOutbox 保留 state/issue/link/reason 和 unknown/creating 等不确定状态。flush 只给历史 Meego job 追加独立 retirement_reason 标记，再从执行队列排除；这不是清理原状态，也不是实际库完全只读。list 投影 native_required/defect_agent_native_required，并返回 previous_state/previous_reason；只读查询不执行 Meego 远端核对。Workbench 的旧 Meego 配置只读展示，无编辑/删除/启用操作，新缺陷自动回写配置只允许 Jira。

Jira publisher 与其原 outbox 流程保留，不能宣称此次退役删除了 Jira，亦不能据此声称 Jira 实际账号发布已验证。provider退役隔离与Jira MockTransport回归通过，真实HTTP/external IO均为0，见 [开发记录](../../mino/docs/development/native-quality-case-first-2026-12-04.md)。

邮箱验证码只从 MIME 解码后的主题与可见正文解析。带验证码语义的主题有唯一数字时，必须由正文确认；主题与正文冲突或主题候选不唯一时拒绝。无主题确认时，正文仍须有唯一数字和验证码标签，不能把版权年份或订单编号当成验证码。收件人、发件人、时间窗口、请求边界和邮件消费去重照常生效。

脚本回调 Nexus 被拒绝时，失败摘要优先保留 Nexus 的具体拒绝信息，状态为 `blocked`，原因保留 `nexus_rejected`；无连接为 `blocked/nexus_unreachable`，不计入断言失败。完整 `run/finished` 事件包含 `nexus_error`（能力、操作、上游错误代码），经过出口脱敏且不附回调参数或账号凭据；仅有异常类型时才显示 `ValueError` 等类型名称。

## 2. 四层套娃里 Scout 占哪两层

上游 MiniOrangeServer 的执行是四层：

| 层 | 归属 |
|---|---|
| ① 任务编排（多设备、多用例、闸门、落库） | Nexus |
| ② 单用例循环（observe → decide → dispatch） | **Nexus**（决策在这层） |
| ③ 动作分发（选 executor） | **拆开**：选路在 Nexus，执行在 Scout |
| ④ 设备动作 | **Scout** |

③ 为什么拆：选哪个 executor 需要知道能力目录和当前连通性（Nexus 有），而执行、处理失败、返回五态是纯执行（Scout 做）。所以 Nexus 算出**唯一一个** `executor_order` 塞进 `EXECUTE`，Scout 照单执行，失败不换路。

## 3. 内部分层

```
server_comm/transport/node.py  ← WS 客户端：REGISTER / HEARTBEAT / EXECUTE / RESULT
        │
        ▼
core.py  ScoutCore             ← execute() / observe() / manifest() / heartbeat()
        │                        纯本地、零网络
        ├─────────────► runtime/          准入 / 写边界 / 绑定 / 脚本运行时
        ├─────────────► router.py         唯一执行器分发（不选路）
        │                     │
        │                     ▼
        │              executors/         adb / ios_wda / playwright / mac·win 原生 + base
        │                     │
        │                     ▼
        │              platform/          各平台截图 / 层级 / 输入 / 脚本
        │
        ├─────────────► screen.py         按平台分派截图
        └─────────────► case_sources.py   用例数据源读取（xlsx / csv / API）
```

**`ScoutCore` 里禁止出现连接形态的分支**（`if 本地 / if 远程`）。core 只认 `ExecuteRequest → ExecuteResult`，transport 是外层的事。

### 脚本输入、执行与证据的依赖方向

`runtime/script_exec.py` 仍是脚本执行入口，保留 `Case`、`App` 和旧导入名，调用时把具体的 `Case` 工厂传给生命周期模块。下列模块不在运行时导入执行入口：

- `script_contract.py`：静态检查与运行时共用的导入策略、异常、动作结果和执行器名。
- `script_yaml.py`、`script_config.py`：脚本仓 YAML 子集、应用身份和环境覆盖；仓库同步和复用计划直接消费。
- `script_pages.py`：从正式工作区文件或调试快照加载页面，使用已有观察匹配锚点并投影定位证据。调试读取捕获字节，不重新读取工作区。
- `script_sdk.py`：步骤作用域与 `case.scout`、`case.nexus` 命名空间；静态检查直接反射同一组 SDK 类，不维护第二份方法清单。
- `script_lifecycle.py`：持有进程内唯一的正式运行锁，从用途识别到资源清理都在原锁区间内。沿用原准入、覆盖、构建与有效断言规则，生成结果并保留未知写入的隔离标记。
- `script_hooks.py`：导入拦截与来源识别放在同一个模块；正式脚本和调试整例复用同一前后置顺序。主体异常优先于清理异常。
- `script_run_resources.py`：封装浏览器运行通道登记、网络恢复、观察摘要刷写和临时资源关闭；网络恢复未核验时不能保留通过结论。
- `script_actions.py`：负责写入准入、渠道分派和异常传播。构建校验可能嵌套读取，因此写入前再次检查连接，记录意图后才能分派。先锁存需要停止的动作失败，再上报结果；若同时上报失败，保留原始未知写入与隔离信息。
- `script_evidence.py`：负责调用参数脱敏、结果与断言记录、观察快照索引。写入前只让本应用的临时观察失效，不丢弃持久网络观察。
- `script_assertions.py`：从当前 Case 登记的结果快照提取事实，核验观察有效性和预期项绑定。断言记录交给 `script_evidence.py`，不经动作分派。
- `script_device.py`：每个 Case 绑定一个 `ScriptDevice`，把动作上下文转换成驱动事件、设备引用和执行上下文。截图临时文件的回收包围证据写入，写入异常也会清理；层级采集保持原始作用域。移动网络续期和恢复仍走单独的维护调用，不占脚本序号。

普通动作路径：`App._device → script_actions → DeviceAction → ScriptDevice.dispatch → Router / executor`。动作层只依赖轻量契约；不会自行创建 `PlanEvent` 或 `ExecutorContext`。适配器在分派时才解析设备，向驱动传递实时写停止检查、网络等待守卫、Web 观察和标准输出附件四个回调，不传 Case 或 App 对象。有 Router 时只调用 Router；仅当 Router 不存在时才直连原渠道，失败不换路。驱动结果交回动作层决定锁存与上报顺序。平台和回调模块直接从 `script_contract` 获取结果类型、异常和 frame 归一化函数，不再反向加载执行入口。

在仓库根运行以下离线检查，使用临时脚本仓和模拟执行器，不操作真机或外部服务：

- `python -B scripts/check_script_inputs.py`：静态扫描不加载执行入口、旧导入兼容、环境继承、快照和定位证据。
- `python -B scripts/check_script_lifecycle.py`：运行锁、磁盘与快照前后置、脚本导入隔离、准入与取消、清理异常和封存结果。
- `python -B scripts/check_script_actions.py`：模拟路由与直连，检查调用意图、执行、结果、断言的顺序，以及观察篡改、过期、写入与上报同时失败和取消。
- `python -B scripts/check_script_device.py`：五平台合成设备、渠道准入、路由失败不重试、执行上下文、实时停止信号、维护通道与截图清理。

## 4. 一次 `EXECUTE` 的完整路径

以 `tap_element`、`executor_order: ["adb"]` 为例：

```
1. server_comm/transport/node.py 收到 EXECUTE 帧
2. ScoutCore.execute：校验 execution_mode（agent / v5）
3. RequestGuard.begin：(run_id, step_idx) 是唯一键
   - 相同键不同内容 → request_key_conflict
   - 相同键仍在途   → request_inflight
   - 相同键已完成   → 直接回缓存 RESULT，不重新执行
4. BindingGuard：连接代际 / 进程代际 / 能力修订 / selected_impl 装配
5. 丢线程池执行，timeout_sec 是硬上限
6. router.dispatch：
   6.1 executor_order 必须恰好 1 个，且 selected_impl.executor 与之一致
   6.2 该 executor 必须在本机注册、supports 这条 cap、且服务该 sn 的平台
   6.3 执行一次，拿到五态（小写）
7. normalize_ui_result：写动作没有 execution 回执 → 收口为 blocked
8. 组装 RESULT：status / executor_used / attempts / elapsed_ms
9. transport 回 RESULT 帧（reply_to = 请求的 msg_id）
```

**V7 合同：任何状态都结束本次尝试。** Scout 不切换 executor、不改序、不追加通道；
`blocked` / `declined` / `fail` / `skipped` 都原样回报，由 Nexus 重新选路。
见 [CONVENTIONS.md](CONVENTIONS.md) §2。

## 5. 一次 `EXECUTE screenshot` 的路径

```
transport → ScoutCore.execute → screen.py
  按 device.platform 分派到该平台实现：
    android    → adb exec-out screencap -p
    ios        → WDA session screenshot
    web        → playwright_hub 的 page.screenshot()
    mac / win  → 桌面驱动截图
  空白帧检测（shot_is_blank）：判空则不当作有效帧
  → RESULT { image_base64, image_mime, width, height, source, data }
```

**不做多通道回退**：截图通道由设备平台唯一决定，`prefer` 之类优先序已删除。
**缩略图不在 Scout 侧做。** Scout 回原图，Nexus 负责压缩成 trace 用的 thumb ——
因为 thumb 只服务 UI，而 UI 是 Nexus 的事。

## 6. 远程通道（已取消）

`remote` executor 与 ClawNode 通道已于 2026-11 删除。现在 Scout 只有
adb / ios_wda / playwright 三种设备通道，加上 macOS / Windows 原生通道（`mac` / `win`），**不监听任何端口**，永远 dial 出去。

历史背景：上游 ClawNode 通过 WebSocket 反连执行端；本仓拆分后从未实现该通道，
只保留了“命令契约与 ClawNode 对齐”的 adb 内部实现（`platform/android/adb_command.py`）。
如果未来需要无 USB 的远程执行，应作为新通道重新立项，而不是恢复注释里的半成品。

## 7. 状态与生命周期

| 状态 | 存在哪 | 重启后 |
|---|---|---|
| 设备句柄 / 浏览器 lane | 进程内存（executor 与 playwright_hub 持有） | 重建 |
| 连通性探测结果 | 进程内存 + 短 TTL | 重探 |
| `(run_id, step_idx) → RESULT` 幂等记录 | 进程内存（`runtime/request_guard.py`） | 内存缓存丢失；持久 attempt、写意图及代际校验阻止跨重启自动重放 |
| 停止闩 `run_id → write_stopped` | 进程内存，取消/超时后单调保持 | 丢失；重启后按新进程代际处理 |
| 截图原图 | 临时文件，用后即删 | — |
| **任何业务数据** | **不存**，全在 Nexus | — |

**Scout 重启不会自动重放设备动作。** 已接单任务的持久记录用于恢复状态；遗留执行标为 interrupted，写入结果未知时保持资源隔离，等待停止和资源处置证据。

## 执行生命周期回归

代码片段保留调试上下文；`script_path` 整例执行从捕获版本加载原文及前后置，复用正式执行的断言/覆盖门禁。空 check 在两条路径都阻塞。用例后置失败仍尝试项目后置，`cleanup/error` 保留各清理失败，主失败优先。

`python -B scripts/check_case_lifecycle.py` 在临时源码与记录目录运行正式执行及真实调试队列，验证生命周期、覆盖、清理、回调分类、数据摘要和重复取码；CI 与打包前运行，不接真实设备或邮箱。取码会话只在内存保存已消费邮件的摘要，按邮箱/收件人隔离，不保存验证码。

邮箱取码先解析 HTML 正文，排除样式、脚本及附件；存在多个不同的候选数字时不猜测验证码。IMAP 每批最多读取 40 封尚未判定的邮件，后续轮询继续向前扫描，受既有截止时间约束。脚本动态邮箱取码必须先调用 `case.scout.otp_request(account)` 捕获 UIDVALIDITY/UIDNEXT，再发送验证码并用 `case.scout.otp(account, request=request)` 获取边界之后的新邮件。请求绑定当前 Case、账号、收件邮箱及策略，只能使用一次，最长 90 秒；整例重跑或调试 reset 清除请求，同收件人重新准备会使旧请求失效。邮箱代际变化及缺少请求均阻塞，不从用例起始时间回捞旧码。固定码兼容原接口。该边界排除准备前已收取的旧邮件；无法证明准备后延迟到达的邮件属于哪次业务发码，需要产品提供可匹配的请求标识才能保证这种关联。
