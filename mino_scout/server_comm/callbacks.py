"""脚本向 Nexus 写入账号、步骤、失败和证据。验证码和模型在本节点完成。"""
from __future__ import annotations

from typing import Any

_OTP_WAIT_DEFAULT_MS = 30_000
_OTP_WAIT_CEILING_MS = 90_000
_DEFAULT_ACCOUNT_SLOT = "default"


def _account_slot(value) -> str:
    from mino_scout.runtime.script_exec import ScriptAbort

    if value is None:
        return _DEFAULT_ACCOUNT_SLOT
    if type(value) is not str:
        raise ScriptAbort("slot 必须是字符串", reason_code="account_slot_invalid", status="blocked")
    slot = value.strip()
    if not slot:
        return _DEFAULT_ACCOUNT_SLOT
    if len(slot) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in slot):
        raise ScriptAbort("slot 无效", reason_code="account_slot_invalid", status="blocked")
    return slot


def account(
    case,
    requirements=None,
    prefer=None,
    data_need=None,
    data_requirements=None,
    *,
    slot="default",
    app_id=None,
    platform=None,
    account_id=None,
):
    from types import SimpleNamespace

    from mino_scout.runtime.script_exec import ScriptAbort

    case._guard()
    wanted_slot = _account_slot(slot)
    if app_id is not None and type(app_id) is not str:
        raise ScriptAbort("app_id 必须是字符串", reason_code="account_app_invalid", status="blocked")
    if platform is not None and type(platform) is not str:
        raise ScriptAbort("platform 必须是字符串", reason_code="account_platform_not_supported", status="blocked")
    requirements = requirements if requirements is not None else case._source_snapshot.get("account_requirements")
    if requirements is not None and not isinstance(requirements, dict):
        raise ScriptAbort("requirements 必须是 all/prefer 对象", reason_code="account_requirements_invalid", status="blocked")
    params = {"op": "account", "slot": wanted_slot}
    if app_id is not None:
        params["app_id"] = app_id
    if platform is not None:
        params["platform"] = platform
    inputs = getattr(getattr(case, "data", None), "inputs", {})
    if "account_id" in inputs and (not isinstance(inputs["account_id"], str) or not inputs["account_id"].strip()):
        raise ScriptAbort("account_id 必须是明确的账号标识", reason_code="account_requirements_invalid", status="blocked")
    if account_id is not None and (type(account_id) is not str or not account_id.strip()):
        raise ScriptAbort("account_id 必须是明确的账号标识", reason_code="account_identity_invalid", status="blocked")
    wanted_id = account_id.strip() if account_id is not None else str(inputs.get("account_id") or "").strip()
    if account_id is not None and inputs.get("account_id") and wanted_id != inputs["account_id"].strip():
        raise ScriptAbort("account_id 与固定输入不一致", reason_code="account_identity_mismatch", status="blocked")
    if wanted_id:
        requirements = dict(requirements or {})
        filters = requirements.get("all", [])
        if not isinstance(filters, list):
            raise ScriptAbort("requirements.all 必须是列表", reason_code="account_requirements_invalid", status="blocked")
        for item in filters:
            if isinstance(item, dict) and item.get("facet") in {"id", "account_id"} and (item.get("op") != "eq" or item.get("value") != wanted_id):
                raise ScriptAbort("指定账号与 id 条件冲突；使用一致的 account_id 和独立 slot", reason_code="account_identity_mismatch", status="blocked")
        requirements["all"] = [*filters, {"facet": "id", "op": "eq", "value": wanted_id}]
    if data_requirements is not None:
        if not isinstance(data_requirements, list) or len(data_requirements) > 20:
            raise ScriptAbort("data_requirements 必须是最多 20 项的列表", reason_code="account_data_invalid", status="blocked")
        params["data_requirements"] = data_requirements
    if data_need is not None:
        if not isinstance(data_need, str) or len(data_need) > 2000:
            raise ScriptAbort("data_need 必须是最多 2000 字的描述", reason_code="account_data_invalid", status="blocked")
        params["data_need"] = data_need.strip()
    if requirements is not None or prefer is not None:
        if requirements is not None and not isinstance(requirements, dict):
            raise ScriptAbort("requirements 必须是 all/prefer 对象", reason_code="account_requirements_invalid", status="blocked")
        filters = dict(requirements or {})
        if set(filters) - {"all", "prefer"}:
            raise ScriptAbort("requirements 只允许 all/prefer", reason_code="account_requirements_invalid", status="blocked")
        if prefer is not None:
            existing = filters.get("prefer", [])
            if not isinstance(existing, list) or not isinstance(prefer, list):
                raise ScriptAbort("prefer 必须是条件列表", reason_code="account_requirements_invalid", status="blocked")
            filters["prefer"] = [*existing, *prefer]
        for key, rows in filters.items():
            if not isinstance(rows, list) or any(not isinstance(row, dict) or set(row) - {"facet", "op", "value"} or not row.get("facet") or not row.get("op") for row in rows):
                raise ScriptAbort("账号筛选条件无效", reason_code="account_requirements_invalid", status="blocked")
        params["requirements"] = filters
    from mino_scout.server_comm.account_claims import identify
    params.update(identify(case, wanted_slot))
    data = dict(case._callback("script.callback", params, 15) or {})
    receipt = data.get("claim_receipt")
    acknowledged = isinstance(receipt, dict) and receipt.get("claim_request_id") == params["claim_request_id"]
    from mino_scout.runtime.secret_redaction import remember
    for key in ("password", "otp", "token"):
        remember(data.get(key))
    identity = str(data.get("id") or data.get("account_id") or "").strip()
    if not identity:
        raise ScriptAbort("这条用例没有租到账号", reason_code="resource_account_missing", status="blocked")
    if wanted_id and identity != wanted_id:
        raise ScriptAbort("Nexus 返回账号与 account_id 不一致", reason_code="account_identity_mismatch", status="blocked")
    from mino_scout.server_comm.account_claims import received
    received(case, {key: params[key] for key in ("claim_request_id", "outer_request_id", "claim_ordinal")}, acknowledged)
    case._mail_to = str(data.get("email") or "")
    policy = dict(data.get("login_policy") or {})
    result = SimpleNamespace(
        id=identity,
        claim_request_id=params["claim_request_id"],
        claim_receipt_supported=acknowledged,
        project_id=str(data.get("project_id") or ""),
        slot=str(data.get("slot") or wanted_slot),
        app_id=str(data.get("app_id") or app_id or ""),
        platform=str(data.get("platform") or platform or ""),
        target_package=str(data.get("target_package") or ""),
        data_need=str(data_need or ""),
        data_matches=list(data.get("data_matches") or []),
        data_match_count=int(data.get("data_match_count") or 0),
        email=case._mail_to,
        phone=str(data.get("phone") or ""),
        username=str(data.get("username") or ""),
        password=str(data.get("password") or ""),
        otp=str(data.get("otp") or ""),
        ident=str(data.get("ident") or ""),
        login_policy=policy,
        otp_policy=policy,
    )
    accounts = getattr(case, "_accounts_by_slot", None)
    if not isinstance(accounts, dict):
        accounts = {}
        case._accounts_by_slot = accounts
    accounts[result.slot] = result
    return result


def _gmail_code(case, policy=None, *, to_address=None, account_id="", request=None) -> str:
    import time

    from mino_scout.plugins.mail_otp import MailOtpError, fetch_otp_via_imap
    from mino_scout.server_comm.mail_requests import consume, finish
    from mino_scout.server_comm.otp_progress import Progress
    from mino_scout.runtime.script_exec import ScriptAbort
    from mino_scout.runtime.secret_redaction import remember

    case._guard()
    policy = policy if isinstance(policy, dict) else {}
    try:
        wait_ms = int(policy.get("otp_max_wait_ms", _OTP_WAIT_DEFAULT_MS))
        poll_ms = int(policy.get("otp_poll_interval_ms", 200))
        if wait_ms <= 0 or poll_ms <= 0:
            raise ValueError()
    except (TypeError, ValueError, OverflowError):
        raise ScriptAbort("验证码轮询预算无效", reason_code="otp_policy_invalid", status="blocked") from None
    recipient = str(getattr(case, "_mail_to", "") if to_address is None else to_address).strip()
    config, window = consume(case, policy, recipient, account_id, request)
    t0 = time.monotonic()
    end = min(window["expires"], t0 + min(wait_ms, _OTP_WAIT_CEILING_MS) / 1000)
    if case.deadline:
        end = min(end, case.deadline)
    remain_ms = max(0, int((end - t0) * 1000))
    tracker = Progress(case, state='waiting', deadline=end, request=request).start()
    diagnostics, progress = tracker.diagnostics, tracker.stats

    def stopped() -> bool:
        case._guard()
        return False

    try:
        if remain_ms <= 0:
            raise MailOtpError('otp_request_expired')
        code = fetch_otp_via_imap(
            **config, since_ts=window["started"], mailbox_boundary=window["boundary"],
            from_allowlist=list(policy.get("otp_from_allowlist") or []),
            subject_contains=str(policy.get("otp_subject_contains") or ""),
            poll_interval_ms=poll_ms, max_wait_ms=remain_ms, deadline_monotonic=end,
            should_stop=stopped, diagnostics=diagnostics, progress=progress,
            consumed_messages=case._otp_messages.setdefault(tuple(config[key].lower() for key in
                ("imap_host", "inbox_address", "to_address")), set()),
        )
        case._guard()
        if time.monotonic() >= end:
            raise MailOtpError('otp_request_expired')
        code = str(code or "").strip()
        if not code:
            raise MailOtpError('otp_mail_code_not_found')
        # Register before reporting or any further callback can expose the value.
        remember(code)
        tracker.finish('succeeded')
        _record_gmail_wait(case, t0, remain_ms, diagnostics, progress)
        return code
    except BaseException as exc:
        reason = getattr(exc, 'reason_code', '') or (str(exc) if isinstance(exc, MailOtpError) else 'otp_wait_failed')
        tracker.finish('cancelled' if reason == 'cancelled' else 'timed_out' if reason == 'script_timeout' else 'blocked', reason)
        _record_gmail_wait(case, t0, remain_ms, diagnostics, progress, error=reason)
        if isinstance(exc, MailOtpError):
            raise ScriptAbort(str(exc), reason_code="otp_environment_unavailable", status="blocked") from None
        raise
    finally:
        finish(case, window)


def otp_status(case, *, request=None):
    """Read existing OTP progress; never prepare a request or fetch another code."""
    from mino_scout.server_comm.otp_progress import snapshot
    return snapshot(case, request=request)


def _record_gmail_wait(case, started: float, wait_ms: int, diagnostics: dict, progress: dict, error: str = "") -> None:
    """把这次邮箱取码的耗时和轮询情况写进执行记录。不含验证码、邮箱地址和密码。"""
    import time

    report = getattr(case, "_report", None)
    if not callable(report):
        return
    from mino_scout.runtime.script_exec import ActionResult
    from mino_scout.server_comm.otp_progress import _ERRORS, _PHASES

    error = error if not error or error in _ERRORS else "otp_wait_failed"
    data: dict[str, Any] = {"source": "gmail", "max_wait_ms": int(wait_ms)}
    for key in ("connection_attempts", "reconnects"):
        if type(diagnostics.get(key)) is int:
            data[key] = diagnostics[key]
    for key, allowed in (("error_code", _ERRORS), ("phase", _PHASES)):
        if isinstance(diagnostics.get(key), str) and diagnostics[key] in allowed:
            data[key] = diagnostics[key]
    for key in ("polls", "messages", "matched"):
        if type(progress.get(key)) is int:
            data[key] = progress[key]
    if error:
        data["reason_code"] = error if error in {"cancelled", "script_timeout"} else "otp_environment_unavailable"
        if error.startswith("otp_") and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in error):
            data["otp_error_code"] = error
    result = ActionResult(ok=not error, summary=error or "已取到验证码", status="blocked" if error else "pass", data=data)
    try:
        report("otp", result, "core", int((time.monotonic() - started) * 1000))
    except Exception:
        # A sealed record must not replace the original cancellation/timeout.
        pass


def _otp_source(case, account):
    """取验证码：账号自带码 → Nexus 登录策略 → 旧脚本仓固定码 → 人工。

    Nexus 策略支持固定码、邮箱收信和人工。脚本仓 otp.code 只保留为旧仓库兼容兜底，
    新项目应在 Nexus 项目环境配置 login_policies，不把验证码策略写进脚本仓。
    """
    from mino_scout.runtime.script_exec import ScriptAbort

    case._guard()
    code = str(getattr(account, "otp", "") or "").strip()
    if code:
        return "fixed", code

    policy = getattr(account, "otp_policy", None)
    policy = policy if isinstance(policy, dict) else {}
    mode = str(policy.get("otp_mode") or "").strip().lower()
    fixed = str(policy.get("otp_fixed") or "").strip()
    if fixed and mode in {"fixed", "auto"}:
        return "fixed", fixed
    if mode == "hitl":
        raise ScriptAbort(
            "Nexus 登录策略要求人工提供本次验证码",
            reason_code="otp_requires_human",
            status="blocked",
        )
    if mode in {"gmail", "auto"}:
        from mino_scout.plugins.state import plain_value, secret_value
        node_id = str(getattr(case.core, "node_id", "") or "")
        inbox = str(policy.get("otp_inbox_address") or "").strip() or plain_value("mail", "gmail", "inbox_address")
        password = secret_value(node_id, "mail", "gmail", "app_password")
        if inbox and password:
            return "mail", policy

    fixed = ""
    getter = getattr(case, "repo_otp_code", None)
    if callable(getter):
        fixed = str(getter() or "").strip()
    if fixed:
        return "fixed", fixed
    raise ScriptAbort(
        "账号没有自带验证码，Nexus 登录策略也没有可用的固定码或邮箱收信：请在 Nexus 项目环境配置验证码策略，或向人要本次验证码",
        reason_code="otp_requires_human",
        status="blocked",
    )


def otp_request(case, account=None):
    from mino_scout.server_comm.mail_requests import prepare

    if account is None:
        return prepare(case, {}, getattr(case, "_mail_to", ""))
    mode, source = _otp_source(case, account)
    if mode == "fixed":
        return None
    return prepare(case, source, getattr(account, "email", ""), getattr(account, "id", ""))


def otp(case, account=None, *, request=None) -> str:
    from mino_scout.runtime.secret_redaction import remember

    mode, source = _otp_source(case, account)
    code = source if mode == "fixed" else _gmail_code(case, source, to_address=getattr(account, "email", ""),
                                                      account_id=getattr(account, "id", ""), request=request)
    remember(code)
    return code


def otp_mail(case, *, slot="default", request=None) -> str:
    """Use an already leased slot; bare calls keep the legacy node-mailbox path."""
    case._guard()
    wanted_slot = _account_slot(slot)
    accounts = getattr(case, "_accounts_by_slot", None)
    account_obj = accounts.get(wanted_slot) if isinstance(accounts, dict) else None
    if account_obj is not None:
        return otp(case, account_obj, request=request)
    if wanted_slot != _DEFAULT_ACCOUNT_SLOT or accounts:
        from mino_scout.runtime.script_exec import ScriptAbort

        raise ScriptAbort(
            f"账号 slot={wanted_slot} 尚未租用，请先调用 case.nexus.account(slot=...)",
            reason_code="resource_account_missing",
            status="blocked",
        )
    # Old scripts called otp_mail() without leasing. Preserve that node-configured
    # IMAP path only when no slot account exists; never lease implicitly here.
    from mino_scout.runtime.secret_redaction import remember

    code = _gmail_code(case, {}, request=request)
    remember(code)
    return code


def llm(case, prompt: str, text: str = "", schema: dict | None = None) -> Any:
    from mino_scout.server_comm.model_call import complete

    case._guard()
    return complete(case, prompt, text=text, schema=schema)


def vlm(case, prompt: str, verdict: str = "") -> str:
    from mino_scout.server_comm.model_call import see

    case._guard()
    # This API means the current screen. Historical frames require vlm_frame.
    case.screenshot()
    return _visual_assertion(case, prompt, verdict, see)


def _visual_assertion(app, prompt, verdict, see, index=None):
    from mino_scout.runtime.script_exec import ScriptAbort
    evidence = {"expected": prompt, "app": app.key, "observation_id": app._observation_id,
                "artifact_id": app._artifact_id, "frame_index": index}
    try:
        result = see(app, prompt, verdict=verdict, **({"index": index} if index is not None else {}))
    except ScriptAbort as exc:
        if verdict == "pass":
            app.case._assert("vlm", "fail" if exc.reason_code == "vlm_failed" else "unknown",
                             **evidence, message=str(exc), reason_code=exc.reason_code)
        if verdict == "pass" and exc.reason_code != "vlm_failed":
            raise ScriptAbort(str(exc), reason_code=exc.reason_code, status="blocked", details=exc.details) from exc
        raise
    if verdict == "pass":
        app.case._assert("vlm", "pass", **evidence, actual=result)
    return result


def vlm_frame(case, index: int, prompt: str, verdict: str = "") -> str:
    from mino_scout.runtime.script_exec import ScriptAbort
    from mino_scout.server_comm.model_call import see

    case._guard()
    try:
        case._shot = case._frames[int(index)]
    except (IndexError, TypeError, ValueError) as exc:
        raise ScriptAbort(f"没有第 {index} 帧", reason_code="observation_missing", status="blocked") from exc
    frame = case._frame_refs[int(index)] if int(index) < len(case._frame_refs) else {}
    case._observation_id = frame.get("observation_id", "")
    case._artifact_id = frame.get("artifact_id", "")
    return _visual_assertion(case, prompt, verdict, see, index=int(index))


def note(case, *messages: str, **fields: Any) -> None:
    from mino_scout.runtime.script_exec import ScriptAbort
    from mino_scout.runtime.note_payload import note_payload
    from mino_scout.runtime.records import scrub

    if len(messages) > 1:
        raise TypeError("note accepts one message")
    if messages:
        message = messages[0]
    elif "text" in fields:
        message = fields.pop("text")
    else:
        raise TypeError("note requires a message")
    case._guard()
    try:
        payload = note_payload(message, fields)
        safe = scrub(payload)
        payload = note_payload(safe["text"], safe["fields"])
    except ValueError as exc:
        raise ScriptAbort(str(exc), reason_code=str(exc), status="blocked") from None
    case._callback("script.callback", {"op": "note", **payload}, 15)
