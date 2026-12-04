# 用例原文与退役来源边界

## 当前边界（2026-12-04 工作树）

Lark/Meegle/Figma provider 执行已退役：Agent 使用官方原生工具机器读取外部资料，完整 table/原修订/ID 清单经 Nexus source_deliver 交付；设计正文用 quality_document_save。Scout 不再持有可执行的飞书读取/授权代理，历史 node.source_read(kind=sheets) 明确阻塞，文件/用例 API 读取仍保留。

来源加载已接入冻结快照：runtime/script_source.py 不再导入/调用 read_sheets，_bounded_range 改为本模块的纯范围校验；script_exec._bind_source 将正式 execution_contract 传给 load_source，来源错误保留 source_* 原因并返回 blocked。来源模块/AST与debug/formal回归已通过；执行通道和观察为合成fixture，来源加载函数未mock，provider IO=0。

## 原生 CASE_SOURCE：native_snapshot

脚本顶层只能声明一次字面量 CASE_SOURCE，kind=native_snapshot 必须包含以下字段，只另允许可选 requirement_id；不执行调用或变量引用来拼来源。

| 字段 | 当前校验与含义 |
|---|---|
| url、case_id、source_read_id | 非空字符串，分别为原来源引用、原源用例ID、Nexus成功来源read_id；每项≤4096字符，url拒绝内嵌用户名/密码，不访问该地址验证 |
| content_sha256 | 64位小写SHA-256，等于成功来源收据的归一化 source_content_hash；不是 source_deliver 原始table哈希 |
| source_text | 精确包含 case_id/preconditions/steps/expectations 四个字符串，每项≤60000字符；case_id与字面量一致，expectations不可空 |
| source_text_hash | 64位小写SHA-256，必须等于 execution_digest(source_text)，是逐例原文哈希，不是全集内容摘要 |
| requirement_id（可选） | 稳定需求标识，沿用 REQUIREMENT_ID 规则，不以环境或脚本目录替代需求身份 |

加载后的 source 保留 url、binding、text、source_read_id、source_content_hash、source_text_hash，transport=frozen_native_snapshot，revision=execution_digest(source_text)。P/S/E条目从原文生成，不另读取外部表格。

- **debug**：debug_session先捕获工作区文件，再从 files[path] 字节解码/AST解析字面量；来源和执行代码来自同次捕获，不回退后来变化的脚本文件。native_snapshot自校验原文哈希，但本地声明不代表Nexus已联网复核该read_id或远端全集。
- **formal**：native_snapshot的 source_read_id/content_sha256 必须与 execution_contract 的 source_read_id/source_content_hash 相同，否则 source_native_receipt_mismatch；执行 bind_source 继续比较原始 source_text 与 source_text_hash，并核对原文生成条目，拒绝 source_text_mismatch/source_clause_mismatch。契约仍绑定固定提交、输入、目标和知识。
- **legacy formal**：feishu_sheet字面量保留旧身份校验，原文直接取 execution_contract.source_text，随后走同一原文/条目门禁，不执行provider读取或双读。没有正式契约的旧字面量debug返回 source_agent_native_snapshot_required，应明确交付native_snapshot，不用历史授权兜底。
- CASE_SOURCE与同名YAML仍不能共存；旧独立YAML来源兼容不等于可以替换正式冻结原文。来源加载成功、静态准入或接单都不构成业务PASS。

来源模块、捕获字节debug、legacy/native formal及receipt/hash/text拒绝已通过tools/check_native_source_snapshot.py，日志为 [/tmp/mino-scout-source-final.log](/tmp/mino-scout-source-final.log)。既有lifecycle/hardening/feedback/obligation/completion/web_auth/authoring回归通过，fixtures已迁移到冻结source seam，详见 [开发实现记录](../../mino/docs/development/native-quality-case-first-2026-12-04.md)。

### 从冻结工作包生成字面量

Nexus source_case工作包保留source_read_id、content_hash、source_ref、text_hash和完整原文text；content_hash映射为native_snapshot.content_sha256，text_hash映射为source_text_hash。mino仓库skills/tool-knowledge/scripts/prepare_case_binding.py接受工作包或data信封，验证complete=true、四字段原文、case ID/expectations和哈希，生成Python CASE_SOURCE或JSON；缺失/省略/partial原文直接拒绝，不以当前ProjectCase或provider重读补写原文。--output独占创建，不覆盖已有文件。新增6项离线检查已包含在helper总14，日志为 [/tmp/mino-delivery-final.log](/tmp/mino-delivery-final.log)。

## 历史 CASE_SOURCE 形状（不是当前直读教程）

外部资料维护前置、步骤和预期，Python 维护实现。下面是保留的旧字面量身份形状，不表示目前可以用节点飞书授权读取，也不要求重写既有 execute-only 原文/固定修订：

```python
CASE_SOURCE = {
    "kind": "feishu_sheet",
    "url": "https://example.feishu.cn/wiki/TOKEN?sheet=SHEET_ID",
    "sheet_id": "SHEET_ID",
    "range": "A2:H1000",
    "case_id": "order_total",
    "columns": {
        "case_id": "A",
        "preconditions": "D",
        "steps": "E",
        "expectations": "F",
    },
}
```

`url` 支持飞书 wiki 表格链接和 sheets 链接。指定工作表（`sheet_id` 或 URL 的 `sheet` 参数）、有限的 A1 范围、稳定用例 ID 及绝对列字母。该范围及列字母保留为历史来源身份，当前formal不再据此搜索远端行或读取表格；实际原文来自派单冻结契约，不把文档链接猜成表格。

每个前置、步骤、预期单元格中一条条目占一行。建议在飞书正文中写稳定编号 `P1: 前置`、`S1: 操作`、`E1: 预期`；也支持中文冒号。不显式编号时按非空行顺序生成 P1/S1/E1 等编号。不要依赖换行排版一个条目，后续增加条目应保留原编号。Python 的 `case.nexus.prep/do/check` 用 `source_ref` 关联这些编号。

原实现通过节点飞书能力连续双读并冻结原文、内容哈希、位置及读取时间；该 provider 已移除，不再执行双读。历史 source.revision/source_hash 和已封存原文保持原样，不读取后来内容来改写旧结论。

当前原生读取授权属于 Agent，不属于 Scout。来源不完整、重复 ID、缺预期或原文/引用不匹配仍不能绕过门禁；新来源哈希、版本和完整清单须明确交付。外部原文变化不自动修改业务断言，也不自动替换冻结 source 或以历史 YAML 消除缺口。

静态 `mino-scout check --require-cases .` 的设计边界是 AST 检查，不导入业务脚本、不调用外部 provider；它不证明运行原文或业务覆盖。来源模块已改用冻结快照加载；本轮来源检查实际经过AST/static准入及formal/debug门禁，但不将该结果另记为任意业务仓库的mino-scout check通过。原执行门禁的 source_read_failed/未执行分类、实际原文覆盖要求保持，不以接单或静态成功替代业务结果。

旧同名 YAML 保留兼容。单条用例迁移到 `CASE_SOURCE` 时删除同名 YAML；两者并存视为配置冲突。`config.yaml` 和页面定位 YAML 不属于用例原文快照，继续保留。

绑定原文预期的 check 不能仅用 `on_page` / `expect(page=...)` 到达页面来覆盖业务：只注册页面身份断言时运行返回 blocked / `check_page_only`，该预期保持未覆盖。使用实际业务文字、状态、数量或数据断言；复合预期仍需人工核对每个条件，门禁不判断全部自然语言语义。静态检查另拒绝 `assert_equal(1, 1)` 等相等字面量凑成功的写法。旧封存报告不重建；新纠正另追加复核记录。


正式执行另与 Nexus 准入的 source_text/source_text_hash 比较；原文变化拒绝，不从旧 sidecar 或后来可编辑 ProjectCase 偷换。旧 YAML 仍可供本地 debug，正式使用时需要包含 source.text 原始单元格并与冻结快照一致。静态命令不读取飞书，正式 Scout 准入只静态检查捕获依赖；来源一致性和实际业务原子覆盖在运行时核验。复合预期保守拆 obligation，逐个 check 并断言；知识 required_refs/used_refs、CASE_ACTIONS 与真实观察回执不等于自然语言语义完全正确。
