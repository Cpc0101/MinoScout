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
