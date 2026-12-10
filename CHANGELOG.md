## 0.1.199 · 2026-12-10

- 设备与 Worker 资源按明确身份隔离；Android UI 自动化、IMAP OTP 与模型限流经受控 broker 协调。
- 有界 iOS 设备发现、WDA 端口与 orphan iproxy 回收；确认退出前不复用端口或释放隔离。
- 运行记录待同步索引、脚本 scratch 安全回收及 Web/桌面缓存和并发准入得到加固。
- 取消/关闭持久化意图；未知动作保持隔离，不把 stop 信号伪装成业务取消。

## 0.1.198 · 2026-12-09

- 发布用户工作树 `8d73c24`：保留 exec stdout 完整制品、结构化升级忙碌原因、各平台调试空闲退出及 Web/flow SDK 原语。
- 保留 0.1.197 已发布的逻辑账号 claim 身份及未决槽位保护；与 Nexus 0.1.194 共用相同协议。
- 分别构建 macOS arm64、Windows x64、Linux x64 原生包与分层制品；发布分发不触发本机安装或在线节点批量升级。
- 构建及清单核验另记发布回执，不代表真实业务断言或跨版本回退实测。

## 0.1.196 · 2026-12-08

- 移除 macOS 合盖辅助功能及续租，保留普通 caffeinate 防休眠；旧系统辅助服务不自动卸载。
- iOS details 探测按设备隔离并发，拒绝身份错配，严格遵守总截止时间并按完成时间缓存。
- 固定版本升级仅回收有所有权和终态收据且无引用的旧载荷；Windows 成功安装备份保留当前事务及三份历史，保护未知和未完成数据。
- API 显式空动作能力不再产生重复警告；服务 stdout/stderr 分流及轮转留存，两个流合计最多 64 MiB，不清理历史日志。
- 冻结自检分别验证协作超时与硬停止，消除准备时间竞态，并保留失败完整诊断。

## 0.1.195 · 2026-12-08

- Web 调试会话空闲 30 分钟后安全关闭；排队和执行片段不被中断，未知写入隔离保留。

## 0.1.194 · 2026-12-05

- 发布已提交的持久资源排队与原始执行恢复修复；本次递增补丁版本，不改变执行协议。

## 0.1.193 · 2026-12-04

- 新增 probe 契约：显式 RUN_PURPOSE="probe" 可在非 tests 目录调试并清除前片段源映射，不执行正式用例生命周期；tests 中的 probe 或已知无断言的 business run(case) 在准入阶段拒绝，未知 helper 仍由运行时原文门禁核验。
- 调试结果明确 formal_case_verdict=null，独立返回接单、调试完成、证据、断言判定与正式结论信号；script admission 失败附带具体 findings，assertions_passed 只由全部真实断言通过。
- 插件能力新增有界 schema 元数据并随注册/心跳传递；Gmail 只声明真实存在的 fetch_otp，未知字段、类型、时间与预算错误在配置或邮箱 IO 前拒绝，不伪造 list/search/read_message。
- 账号跨 fragment 生命周期、无断言 probe、支付断链不扩成全批阻断和正式证据分离均有隔离回归。

## 0.1.192 · 2026-12-04

- 删除飞书/Lark、Meego、Figma 执行代理和 Meego 直接 HTTP 缺陷发布器，Agent 使用官方原生工具；保留历史配置、凭据、未知写和 Jira 既有能力。
- 用例来源改为 native_snapshot 冻结原文与收据/hash；formal 使用固定执行契约，debug 解析同次捕获字节，不再远端重读来源。
- 完整来源范围与逐例脚本绑定分离，支持逐例推进与可复用准备经验；来源/原文/收据漂移明确拒绝。
- 迁移离线生命周期与执行回归到冻结来源 seam；保留正式证据门禁，静态或接单成功不冒充业务通过。

## 0.1.191 · 2026-12-03

- 飞书 `docs +fetch` 增加字符分页：正文按 200000 字节原生输出上限读取，返回 offset、next_offset、total_chars、content_sha256、truncated/has_more 与 complete。
- 后续页必须绑定 expected-content-hash；来源变化返回 409，offset 非法返回 422，缺 hash 时不派发，禁止把不同快照拼接为完整正文。
- CLI 429/99991400 保留 retry_after、retryable 与禁止自动重放语义，供客户端冷却和未知写隔离使用。
- 校验：127524 字节、27 页的 Unicode 原文重建、哈希、变更拒绝、截断和限流离线检查通过；未使用凭据、目标 UI 或真实飞书网络。

## 0.1.190 · 2026-12-03

- Nexus SDK 新增 `case.nexus.account(..., account_id=...)`，显式账号身份复用既有 `id eq` 选择合同；固定输入冲突和返回值身份不符使用 `account_identity_mismatch`，非法 ID 使用 `account_identity_invalid`。
- 同一账号槽位的不同身份由 Nexus 返回 `account_slot_already_bound`；独立槽位可绑定不同账号，重复绑定同一身份保持幂等。
- 编写文档与协议文档同步，补充成功、冲突和错误码语义。

## 0.1.189 · 2026-12-03

- 正式执行只使用已验证并冻结的单一控件定位；探索/备用选择器返回 blocked，零/多命中不选首项，正式失败不得吞成 PASS。
- 新增只读取证导出 `records export`：在线备份包含已提交 WAL，不改源库，不复制活动 WAL/SHM。
- 更新检查按语义化版本比较，已高于公开 latest 的安装不再被建议降级。
- 补充来源分页与完整性、SDK 发现、未知写原点、编写调查进度、Web 认证发现与校准相关检查。

## 0.1.188 · 2026-12-02

- 保留 note 嵌套 JSON、长字符串及列表，超限或非法载荷明确 blocked，不再静默裁剪。
- 统一消息、深度和字节预算，递归脱敏敏感字段；落盘与回调使用同一结构。

## 0.1.187 · 2026-12-02

- Nexus 地址身份加固：生产入口必须为公开 HTTPS 且无开发端口，开发环境仅允许固定本地入口；持久凭据与 token 绑定规范化 origin，切换来源即清除旧凭据。
- 注册、worker 与记录同步按控制面 origin/owner 绑定，旧来源的迟到结果不能写入新身份；调试、探针与恢复路径保留未知写隔离。
- 飞书 CLI 仅接受官方 HTTPS 资源与 `as=user|bot`，输出按 48KB 有界返回并显式标记截断；新增 CLI capabilities 查询。
- 新增 Figma 只读插件：索引、节点快照、交互与临时图像 URL，版本/作用域/哈希校验，不执行官方 JavaScript 或替代目标 UI 取证。
- 存储与资产设置按运行作用域隔离，新增来源读取、环境边界与运行时存储工作器检查。

## 0.1.185 · 2026-12-01

- 新增 reuse-plan environment 范围，保留来源全集，仅检查当前环境完整适用用例与前置；旧 full/smoke 合同不变。
- 配套 Nexus 0.1.161 分项固定清单与单次全量门禁；协议、设备执行及未知写隔离保持不变。

## 0.1.184 · 2026-11-30

- 新增 case.flow 输入校验、阶段预算/证据、并发公共阻塞缓存与只读阶段核验；未知写隔离和正式断言门禁保持不变。
- 提供有界 debug.wait / record.wait 及脱敏网络记录，curl 仅导出不执行。
- 源码快照使用有界内容/哈希缓存，保留源码一致性检查；注册与心跳显式声明 case.flow v1 能力。
- Windows 的 ctime 是创建时间，不用作内容缓存命中依据，避免恢复 mtime 后误复用旧源码；保留读取一致性检查。
- 发布 CI 增加阶段、等待、网络脱敏及缓存工程检查。没有执行 hi3d 业务付款或性能 benchmark。

## 0.1.182 · 2026-11-30

- 唯一用例源：`case_source_read` 回执是唯一权威全集，`reuse-plan` 比对回执 `units` 与脚本实现，45/80 直接列出缺的 35 条；smoke 只能缩小本次运行，不能缩小全集。
- 跨环境复用预检：新增 `mino-scout reuse-plan --env <env> --requirement <REQ> --source-receipt <json>`，在租设备、下发 `script.run` 之前返回 identity / fixture / 未实现 / 环境分叉 blocker，`next_action` 明确 `provide_source` / `ask_user` / `fix_config` / `fix_script` / `run`。
- 身份继承：`config.yaml` 应用级 package / bundle id / URL 为默认值，`envs.<env>` 只覆盖真实差异；缺 env 块不再报错。平台必需身份缺失时 `blocked` 并指向具体字段，不猜。
- 环境差异只放 `fixtures`：`config.fixture(name)` 缺失即 `fixture_missing` 中止，不回落到其它环境；`reuse-plan` 可追踪经 `flows/` helper 间接取用的 fixture，并输出精确到 `apps.<key>.envs.<env>.fixtures.<name>` 的问题。
- 原文范围校验：`CASE_SOURCE` 记录全表 `content_sha256`、实际 range 与行数，range 截断或原表变更报 `source_content_changed`；支持显式 `spreadsheet_token` 固定被读取的表。
- 静态检查新增 `requirement_env_fork`、`case_duplicate_implementation`、`env_branch`、`source_identity_diverged` 等，跨环境复制脚本或按环境分支会被拒绝。

## 0.1.181 · 2026-11-29

- 修复验证码进度心跳的时间边界：心跳按上次发布时刻排程，不再因 1.0s 最小间隔被丢弃并把首条进度推迟到 2s 后；macOS 打包自检改为等待心跳落盘而不是固定睡眠。

## 0.1.180 · 2026-11-29

- 新增独立 API 平台与 `case.api`：真实 HTTP、冻结响应，状态/字段/头/时延/Schema 断言，指定字段取证与凭据脱敏；API 目标不借用 Web/桌面 UI 执行器。
- Allure 报告：封存记录生成标准结果，跨 Scout 分块汇聚并在本地资产库渲染自包含 HTML 与 ZIP；报告与附件不入脚本仓，Nexus 只保存有界索引。
- 缺陷回写：正式业务失败进入本地 outbox，认证守护线程恢复发送；Jira/Meego 指纹查重、复现评论、证据附件回读，未知创建/评论/附件只读核验不重发。
- 数据矩阵：共同输入与逐行输入合并后独立 unit/session/attempt，失败按精准单元更新；重复行、歧义目标与超大矩阵拒绝。
- 页面资产：完整 Scout 结构生成唯一原生选择器并逐个回读数量，失败恢复页面配置，构建失效与重复采集幂等。
- 移动网络只读断言：Android OkHttp / iOS URLSession SDK 沿应用原客户端接入，动作前冻结请求窗口，失败日志自动进入记录与 Allure 附件。
- 弱网/离线/限速：移动端连接租约与 Web CDP 真实条件切换，断言读回真实状态、字节与时延，结束恢复；超时与取消仍按进程树退役核验。
- 配套 MinoNexus 0.1.155、MinoWorkbench 0.0.86、mino 0.1.37。真实手机、真实缺陷租户与线上部署验收仍以实际运行记录为准。

## 0.1.179 · 2026-11-29

- 正式执行强制对用例及可达依赖做静态准入，冻结原文、提交、输入、目标、构建及已审核知识。
- 仅正文实际进入才计执行；空操作、空断言、页面身份替代业务预期、自造或过期观察均不能通过。
- 复合预期保留原子判定与知识使用证据；strict 精确比较，非 strict 仅折叠空白与大小写，不删除金额或折扣符号。
- Web 新增真实 hover；网络、焦点与剪贴板断言绑定冻结观察。调试检查点按依赖哈希失效，不被无关新增用例影响。
- 配套 MinoNexus 0.1.154 与 MinoWorkbench 0.0.85；源码及隔离回归通过不代替真实业务验收。

## 0.1.178 · 2026-11-28

- 空格、大小写和连写不再把文字断言打成失败，包括 strict。
- 版本不符时，用例输入里的 package_path 或 https package_url 会先安装再读版本。

## 0.1.173 · 2026-11-27

- 父进程独立核验取消/超时的执行进程树；同代际停止证明与原 UNKNOWN 结果分离，停止后释放准确 Web lane。
- PID 与创建时间绑定，强杀前冻结并复核子进程，避免遗留浏览器；停止证据不足仍隔离。
- IMAP 单次 I/O 上限由 5 秒改为 25 秒，仍受整体等待窗口限制，不重发业务操作。
- 发布检查覆盖真实原生子进程取消/超时、历史结果不变与下一 lane 申请。

## 0.1.172 — 2026-11-26

- Page script failures retain credential-free executor_failure categories and phases in sealed action evidence; JavaScript source, exception messages and page contents are not copied into diagnostics.
- Timeout setup failures before evaluate report execution_started=no. Errors after entering evaluate remain unknown and isolated, including JavaScript SyntaxError; no replay or automatic release.
- CI runs Web interaction smoke checks covering preparation versus execution failures, diagnostic redaction and preserved unknown-write fences.

## 0.1.171 — 2026-11-26

- Note accepts a positional message alongside a text field, preserving legacy keyword messages and sensitive-field filtering.
- Unhandled script exceptions are BLOCKED with script_failed, not product assertion FAIL. Explicit assertion failures remain FAIL.

# Changelog

## 0.1.170 — 2026-11-26

- 新设备写动作在尚未记录 tool/call 的入口最多等待连接恢复 60 秒；持续检查取消、运行期限和已有未知写闩锁。超过期限明确记录 admission / execution_started=no，不重放已开始或结果未知的写操作。恢复连接不等于恢复执行授权：跨进程保留连接改变闩锁，无法重新证明 owner/资源 epoch/generation 时明确 safe-fail；原生 Web 实际写边界再次检查。
- Nexus 回调区分不可达、断线、超时、传输异常、无效应答和业务拒绝；父子进程保留失败类别，单次发送，不自动重试。预算必须有限且在 (0,86400] 秒，拒绝 nan/inf/非正值；核对 RESULT run_id/step_idx 与类型，私有 IPC 请求 ID 隔离迟到回复。
- 连接清理立即结束旧连接的应答等待；注册成功后重置重连退避并立即启动持久摘要同步。
- 连接诊断增加原始异常类别、底层 cause 类别/errno、收发关闭码、连接存活时长和 ping 延迟；不记录凭据。
- record.sync 日志明确 sent_version、ack_version、status、sealed，并区分无应答、拒绝和 ACK 不匹配；仅持久 ACK 对应版本，较新终态仍留 outbox，不影响写隔离。
- 增加隔离离线契约检查，包括 running 748 在途时生成 sealed 833 的 ACK 竞争。验证与发布边界见 docs/CONNECTION_DIAGNOSTICS_0.1.170.md。
