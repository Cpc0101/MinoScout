# 邮箱能力与断言边界

`plugin_status` 的 Gmail 项包含 capabilities、capabilities_status。已上报的唯一能力是 `plugin.gmail.fetch_otp`；旧节点未上报为 not_reported，不根据 installed/configured 或版本猜能力。配置就绪与具体调用成功独立。

能力描述提供 input_schema、execution_required、permissions、result_fields、semantics、unsupported，不含邮箱配置值、密码或验证码。权限为已核验的节点 owner 与本机已配置的 IMAP 只读访问；仍受原绑定/运行/截止时间限制。

| 参数 | 合法范围 |
|---|---|
| to_address | 精确收件人字符串，最长320；绑定执行必填 |
| since_ts / deadline_ts | 有限正数 Unix 秒；since 不晚于当前，deadline 晚于当前及 since；绑定执行必填 |
| from_allowlist | 最多100个非空字符串，每项最长320 |
| subject_contains | 最长1000字符串 |
| poll_interval_ms | 整数200–90000，默认200 |
| max_wait_ms | 整数1–90000，默认90000；绑定执行须显式提供 |

类型/边界/未知参数失败在读取配置与访问邮箱前返回 otp_parameters_invalid、operation_executed=false、真实 schema 和 business_verdict=not_evaluated。不忽略 search/list/body 等未知参数，也不回显其值。时间边界还受实际当前时间校验，schema 不能表达全部动态条件。

成功结果是 code/source/otp_diagnostics，不提供完整邮件正文/列表。from_allowlist 和 subject_contains 是 OTP 候选筛选条件，不是可供业务断言审计的完整邮件回执。取码成功不是登录成功，更不是开奖邮件标题/发件人/正文匹配。

`plugin.gmail.list/search/read_message` 当前没有实现，返回 unsupported_capability 及真实能力清单。只阻塞需要邮件内容证据的断言；有其他独立证据路径的用例照原依赖继续，不能误标为产品 FAIL。

邮件内容读取不能复用 fetch_otp 的结果假装实现。若新增，应独立声明只读能力、owner/邮箱范围、精确消息身份/时间筛选、有界分页、字段 schema、正文/附件大小限制及受控证据保留；默认不返回其他人的邮件或凭据。本轮只修复真实能力发现和严格参数校验，未新增邮件列表/内容检索。
