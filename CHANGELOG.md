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
