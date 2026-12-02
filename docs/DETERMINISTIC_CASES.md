# 确定性用例、模型策略与业务报告

脚本声明 `RUN_PURPOSE`（authoring/verification/regression，缺省 regression）与字面量 `MODEL_POLICY`。模型缺省关闭；旧 `expect(page=...)` 继续验证页面，`expect(prompt=...)` 需要 `allow_model=True` 和显式原文关联策略。固定文字/状态/数量/值迁移为 `expect_text/state/count/value`，不能删掉业务预期以获得零模型运行。

`MODEL_POLICY={"mode":"allow","max_calls":1,"timeout_ms":15000,"total_timeout_ms":15000,"allow":[{"kind":"vlm","source_ref":"E1","purpose":"visual_assertion","reason":"原文要求复杂画面语义验证","max_calls":1}]}`。LLM 对应 text_assertion；VLM 描述对应 exploration，仅在 authoring 允许。全部调用经统一门禁，绑定当前作用域引用，失败也消耗次数，网络超时受单次/总预算和用例剩余预算限制。model/call/result 记录用途、耗时与服务返回 token，不保存模型密钥或请求图像。

确定性断言精确比较原生观察；`wait_for` 只轮询读操作，最终产生一次 assertion/result。截断观察不能证明总数或不存在，缺状态不能猜；读取秘密内容始终未核验。iOS XML、桌面 JSON 可访问性树在运行时归一化，原始记录仍保留。

`app.observe(control, field=...)` 提供业务 flow 的只读信号：visible/enabled/checked/selected/focused/value/text/count；text_present 另传精确 text，可限定控件。返回 data.value/known/detail/observation_id/artifact_id，未知事实保留 known=false，不注册断言。操作 status=pass 只表示观察已返回。业务阶段规则在应用脚本仓维护，通用阶段观察、有限等待、对象读取与关联验证直接 import `mino_scout.runtime.business_state`。明确的单次生成模板在 Scout 包的 `mino_scout.templates.script_repo.flows/generation.py`，用 `importlib.resources.files` 读取后放入应用 flows 并配置真实控件。用例在原文 check 中用 expect_* 或 assert_equal 验证最终业务条件。没有缺数据自动构造、换号或写入重试策略。

Agent 调查进度通过 Nexus MCP agent_workflow_* 保存到服务端数据库；Scout 不保存此进度，不访问 Nexus 数据库。Scout 的 records SQLite 继续保存本节点执行事实与证据。

OCR 是执行 Scout 的可插拔本地观察后端：macOS Vision（Swift 编译器，首次编译计入预算，按源码与系统架构指纹缓存，后续用例复用），其他宿主 Tesseract CLI（需预装及匹配语言包）。没有新增 torch/paddle/opencv 或云端图像依赖。后端接收当前应用截图并返回文字、置信度和像素边框，region 为归一化 [left,top,right,bottom]。无引擎、识别不足、多候选或画面变化明确 blocked。`ocr_text` 是显式页面选择器，原生失败后不自动换路径；相对目标需要文字和 left/right/above/below 关系，禁止猜无字图标。

Web OCR 使用当前视口和明确 viewport_pixels 坐标；iOS 转为 WDA 点；Android 明确使用 screenshot_pixels，按截图与屏幕尺寸换算，避免小像素坐标被误当千分比；桌面使用绑定截图的千分比坐标。OCR 完成后重新确认目标区域像素稳定，再进入已有平台写边界。执行器、设备隔离和租约规则不变。

完成时 Scout 从实际原文、断言与事件生成 test_report：按预期聚合 pass/fail/unknown/not_run，保留失败优先级、证据序号、预期/实际、执行阶段、首个失败作用域及模型消耗。suspected_product 仅表示业务差异待归因，不能宣布产品缺陷；定位/脚本/策略错误归自动化，资源/观察不足归阻塞。索引最多展开 50 条，完整事件仍归执行 Scout。Nexus 两种部署只接收有界索引，Workbench 默认展示业务结论，按需查看执行诊断。断言总数与业务预期数分别统计。

验证使用隔离临时目录 smoke、原生 OCR 合成图片和 Workbench API fixtures；不访问团队业务库、不跑 pytest。真机验收与实际性能测量单独完成。

Web 用例级 URI 和账号认证快照见 [WEB_AUTH](WEB_AUTH.md)：`launch(uri=...)` 直达入口，`save_auth()` 显式准备，`launch(account=..., auth="required", ...)` 恢复并校验身份与目标页；准备检查不增加业务断言计数。

Web 悬浮使用 `app.hover(control, timeout_ms=5000)` → `hover_element` → Playwright 原生 locator.hover。目标在当前 frame/Shadow/row 作用域内必须唯一，不选第一个候选；timeout_ms 只接受 1..60000 的整数。悬浮动作成功后还需核验浮窗、遮挡等业务状态。定位/参数失败注明 execution_started=no；动作开始后异常保留 write_outcome_unknown 与资源隔离，不 force、不用 JS 事件替代，也不盲目后备重试。能力由本地执行器的支持集合派发，不增加协议字段。


正式运行要求 case_execution.v1 冻结契约与 Scout 静态准入。CASE_ACTIONS 绑定原文 S 到真实 capability，CASE_KNOWLEDGE 绑定关键审核修订到具体核验。复合 E 用 check(..., obligation="E1.1") 分项执行。assert_equal/fact 接 app.observe 的真实信号，界面外回执通过 nexus.observed(result,path) 提取，不接受常量、自造 actual、未知字段或写后的过期观察。business_state 仅公开名称的 from-import 可用于应用 flows；不能导入其他私有 Scout runtime 或修改运行时字段。

strict=true 精确匹配，不启用 loose_text。非 strict 的容错仅折叠空白和大小写，不能删价格/折扣符号；accepted_difference 仍不计完整正式通过。execution_evidence 留 admission、全量 atom_counts、关键知识使用和实测构建，case_body_started 记录正文调用，与 worker 启动分开。完整说明见协议「正式脚本冻结与证据准入」。


## 编写探索与正式执行边界（2026-12-02）

`case.authoring` 是只读运行时属性：只有 Scout debug lane、authoring purpose、无正式 execution_contract 时为真。单独在脚本写 `RUN_PURPOSE = "authoring"` 不授予正式执行探索权限；正式下发该探针在准入阶段返回 `blocked/authoring_requires_debug`，不执行设备动作。

- 编写：可以用 role/name_regex、已观察的别名候选或备用选择器确定业务组件；每次仍必须唯一匹配。未确认的非断言步骤可调用 `case.nexus.inconclusive(message, details=...)` 记录 expected_aliases、actual_candidates、url、screenshot 的 Scout artifact ID，然后继续独立探针。没有合适候选时只记录，不随机点击。未知写结果、取消、预算与真实断言失败不能软化。
- 正式：复用已验证并随提交冻结的单一控件定位，不运行候选发现或备用选择器链。正则探索／备用选择器返回 `blocked/locator_exploration_denied`。零／多命中均不选择首项，也不改用坐标。页面观察字段为 null 时结果未知。文字断言严格匹配，不接受编写阶段的 loose_text 差异。
  正式 Web 控件动作默认强制唯一定位，包括没有显式 `require_unique` 的旧页面配置；纯文本定位只精确解析该文本节点，不遍历 button/link/placeholder 等不同控件类型。集合观察仍允许多个节点，但不能拿集合首项作为点击对象。
- `inconclusive` 只在编写的非 check 步骤继续；正式调用会记录并锁定 blocked，后续写操作停止。check 不允许降级；已锁定的断言失败／未知写回执优先保留。软失败步骤不计原文覆盖，不授予 path_validated，不能转换成业务 PASS。报告带步骤与证据列表。
- debug note-only 只产观察记录，不能作为业务通过。正式仍要求原文覆盖、真实断言、冻结组件与操作映射。

`app.expect_observation(app.observe(...), expected, operator=...)` 仅接受当前应用已登记、未过期且 known 的原生观察。固定比较符为 equal/not_equal（类型一致）、contains/not_contains（非空文字）、contains_all/contains_any（非空文字列表）、has_token（独立词）、lte/gte（有限数值，不接受布尔值）、length_lte（文字长度）、selected_count（唯一“已选N个”文案）、format（固定 date_present/usd_conversion_formula 文法；不执行调用方正则）。texts/values 提供完整且有界的原生集合观测；超过100个节点、缺字段、null或敏感值均为未知。不接受自造 ActionResult、任意 Python predicate 或写后的旧观察。class 的 is-disabled 使用 has_token 而非任意子串。

反例：新增地址入口未找到，编写记录 inconclusive 后，后续金额断言即使成功也不能将整例判 PASS；正式在固定入口失效处就阻塞，不能扫描候选并继续付款。

`app.screenshot()` 返回 data.artifact_id，可用于 inconclusive 证据引用，不读取运行时私有字段。只读取证导出见 [RECORD_EXPORT](RECORD_EXPORT.md)。

### 自动片段调查预算与校准条件

`case.flow` 的 `automatic_fragment_progress` feature 表示 debug worker 已接入自动检测，不需每段脚本手动调用 progress。原生读取事实连续三次无变化（首次读取不计重复）返回调查阻塞；换请求ID、代码注释或节点临时ID不能重置。检测在片段结束发生，不中断正常的有界轮询；没有结构化读取、准入失败、正式执行、真实业务FAIL和未知写不会被冒充为“已验证”。新的实际事实可继续调查。显式 `case.flow.progress` 仍可用于更早的业务路径熔断。

正式映射的条件可以单独绑定，业务断言保持原值：

```python
value = app.observe(control="result.message", field="text")
role = app.observe(control="identity.role", field="text")
tenant = app.observe(control="identity.tenant", field="text")
locale = app.observe(control="settings.locale", field="text")
flags = app.observe(control="settings.enabled_flags", field="texts")
case.flow.calibration_context(value, path_id="project.create", uncertainty="entry_equivalence",
                              role=role, tenant=tenant, locale=locale, feature_flags=flags)
case.nexus.assert_equal(value, "Created")
```

以上控件必须由项目实际页面定义，不能照抄假定存在。condition readings 与业务读取必须属于同应用、同身份、未被写操作失效；正式目标、实际构建和输入必须一致。flags hash 是实际完整对象／列表的 execution_digest，inputs_hash 是正式输入的 execution_digest。`calibration_context` feature 未声明的旧节点不能调用该API。
