# Scout 只读取证导出

执行记录采用 SQLite WAL。直接复制活动 `records.sqlite3` 会遗漏尚在 WAL 中的已提交事件；对活动数据库使用 `immutable=1` 也不能作为一致性取证方案。`SQLITE_CANTOPEN` 不是脚本被判失败的业务原因，也不是有意禁止取证；具体原始失败仍需区分路径、权限与 WAL/SHM 状态，不能凭错误码认定根因。

新增 CLI `mino-scout records export` 通过 SQLite online backup 创建独立快照。它只读打开源，包含快照时已提交的 WAL 数据，不包含未提交事务；不复制活动 WAL/SHM，不覆盖源或已有目标。输出文件权限为 0600，完成后执行 quick_check 并返回 SHA256、字节数、attempt 数。备份等待有 30 秒上限。

两种入口：

- `--account-profile`：使用公开 Scout 记录回执里的 64 位账号命名空间，按当前进程的开发/正式环境定位记录。
- `--records-root`：使用公开记录回执给出的准确 records/execution 根目录，不读取生命周期配置。这使源码 CLI 可以只读导出正式节点的记录，不切换、共用或修改正式配置，不启动/重启 Scout。

两种入口互斥；均需 `--task-id` 和 `--output`。根目录必须是真实目录，目标必须是根目录之外的新文件。用 `mino-scout records export --help` 查看参数。源内容仍为敏感取证材料，目标文件不会脱敏；不要把完整快照提交到脚本仓库。

2026-12-02 现场验证：用源码 CLI 的 `--records-root` 导出 `CR261202083731108` 成功，快照包含 1 个 attempt，114585600 字节。该验证不是当前冻结安装版已经提供此命令的证明；发布版支持需随修复 build 验证。

### 查询与重送永久拒绝的摘要

Scout 对经过请求身份校验的 Nexus 明确拒绝（例如 `record_terminal_conflict`）隔离对应 attempt 的**精确摘要版本**。断线、超时、暂时找不到原记录、未知错误和不匹配的回复均不会当作永久拒绝。隔离不是 ACK，不改变测试结果，不删除本地事件和附件。

先从日志定位 task，检查原拒绝原因、节点归属和走的记录库，修正绑定或兼容性后再用同一账号的原记录重送：

```sh
mino-scout records dead-letters --account-profile "$PROFILE" --task-id "$TASK"
mino-scout records redrive --account-profile "$PROFILE" --task-id "$TASK" --attempt-id "$ATTEMPT" --version "$VERSION"
```

`summary_requeued` 仅表示已重新入队，应等待 Nexus ACK；不会重放设备命令。已被较新版本替代、已确认或不存在的摘要不能重送。也可使用 `--records-root` 指定原**活动**记录根；存在旧记录分片时请用 `--account-profile` 让重送唤醒当前 daemon 的索引。

### 托管槽位：切换到 V2 记录交接

`records export` 是单任务取证；EdgePool 换班用的是 `manifest → pack-delta → import-verify`，两者不可互换。部署前暂停自动及手工换班，保留旧实例和磁盘。

新版 Nexus 对每个托管连接区分“已注册”和“已确认可派单”。即使旧 Scout 有正代次，如果不会发送 `slot.state_ack`，在新版 Nexus 上仍只能收尾，不能接新任务。请在同一维护窗完成升级；普通非托管节点不需要该回执。

1. **盘点现有 Active，再升级 Nexus。** 确认槽位 ID、真实 `host_instance_id`、Hub 已分配代次和 Nexus 已接受的代次。存量 Active 若为 0/未设置，不可直接换班：先停止派发并在旧栈上等任务完成、摘要被确认，再进入维护窗；新 Nexus 会拒绝代次 0 的托管注册。保留 Nexus 的持久化代次记录，不要靠重置水位或直接改 Hub JSON 重新接管。
2. **两侧更新 Edge worker 和 Scout。** 两台 worker 必须支持远端分块暂存/传输；源端与目标端的 Scout 都必须支持 V2 包及状态回执，再启用新版 Hub 的换班。给守护进程和控制 CLI 使用相同的槽位目录、槽位 ID 和各自真实的实例 ID。旧 Active 按宿主分配的正代次重启；从未分配过代次的槽位由宿主初始化，不能人为跳过已存在的水位。新实例启动角色必须是 `standby`，未激活不注册、不接单。变更启动环境后重启相应服务，单独给 CLI 设置环境不能更新运行中 daemon。使用环境令牌时，将 `MINO_NODE_TOKEN_ORIGIN` 明确绑定到 `MINO_NEXUS_URL` 的 HTTPS 源；不接受 HTTP。
3. **先放行一个槽位。** 核对 Active 的 `slot status --json` 中 `registered=true`、代次与实例；Standby 应为 `standby`、`registered=false`。随后由新版 Hub 串行执行排空、远端传输、导入校验、预留更高代次、激活与旧实例退役。不要在 Hub 上手工拼接 VM 本地路径。V1 包不能导入新端，旧端也不能作为 V2 校验器；混用版本时不要启动换班。导出按策略过滤已同步 PASS 数据，不删除源分片；不要为了缩包先手工 prune。

**恢复以回执为准：** 在请求激活前中断，可凭同一次 `drain_request_id` 恢复旧 Active，收到 Nexus 确认在线后再派发。部分导入不激活目标；重试同一包会跳过内容相同的分片，不覆盖冲突或在执行的任务。已发出激活但结果不明、宿主重启留下未完成交接、或旧实例停止失败时，保留卷与交接记录，暂停后续换班；核对 Nexus 当前实例/代次、两端状态和 Hub 持久记录后再对账。不能把超时当作未激活去恢复旧端，也不能回退或复用已预留的代次。旧实例清理只在退役已确认后进行。

**记录侧的阻断原因：** `pending_record_sync` 非零但 outbox 为空时，检查上面的 `dead-letters`；隔离永久拒绝的版本不是 ACK。追平最新摘要水位前，换班不会将它算作排空，裁剪也不会删除相应证据。`record_task_root_conflict` 表示同一 task 同时存在于 `records/` 和 `workspaces/execution/`；保留两个分片核对，不能通过删除一个来强制放行。导出预算按 SQLite 快照与附件占用估算，不含不进入包的 Git 工作区；这不是 VM 可用磁盘空间的保证。

同一包在导入回执丢失或刷盘失败后可以重试：目标已正常 ACK 的版本不重新入队；除了能用单调 ACK 完整解释的差异，证据、执行状态或记录身份不同仍然报冲突。新安装的证据和 SQLite 文件完成刷盘（POSIX 还会同步目录）后才返回成功。

**排空与退役排查：** `drain_audit_unavailable` 表示本轮无法读取完整计数（负数是未知，不是零），`drain_receipt_changed` 表示确认时已有更新回执；两者都不授权交接。可以用原 `drain_request_id` 重试。记录扫描不占用心跳节拍。若 `slot status` 显示 `state=retired, running=true, pid=0`，说明尚不能证明守护进程已退出（例如 PID 文件丢失但单实例锁仍占用）；应等待进程释放锁，不能据此回收实例。
