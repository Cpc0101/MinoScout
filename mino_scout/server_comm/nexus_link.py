"""Scout 把脚本里的账号、验证码和模型请求交给 Nexus。"""
from __future__ import annotations

import math
from typing import Any


class NexusCallbackError(RuntimeError):
    """Local transport diagnosis; never implies a callback can be replayed."""

    CODES = frozenset({"nexus_unreachable", "nexus_disconnected", "nexus_timeout",
                       "nexus_transport_error", "nexus_invalid_reply", "nexus_invalid_budget",
                       "nexus_reply_identity_mismatch", "nexus_revalidation_rejected"})

    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in self.CODES else "nexus_transport_error"
        super().__init__(self.code)


def callback_budget(value):
    try:
        budget = float(value)
    except (TypeError, ValueError, OverflowError):
        raise NexusCallbackError("nexus_invalid_budget") from None
    if isinstance(value, bool) or not math.isfinite(budget) or not 0 < budget <= 86400:
        raise NexusCallbackError("nexus_invalid_budget")
    return budget


def validate_reply(request, reply):
    from mino_scout.server_comm import protocol as P
    if not isinstance(reply, P.Result):
        raise NexusCallbackError("nexus_invalid_reply")
    if (reply.run_id != request.run_id or type(reply.step_idx) is not int
            or reply.step_idx != request.step_idx):
        raise NexusCallbackError("nexus_reply_identity_mismatch")
    status = getattr(reply.status, "value", reply.status)
    if (not isinstance(status, str) or status not in {"pass", "fail", "blocked", "declined", "skipped"}
            or (reply.data is not None and not isinstance(reply.data, dict))
            or (reply.extra is not None and not isinstance(reply.extra, dict))):
        raise NexusCallbackError("nexus_invalid_reply")
    return reply


def pipe_call(pipe, request, timeout):
    import time
    import uuid
    from dataclasses import asdict
    from mino_scout.server_comm import protocol as P

    timeout = callback_budget(timeout)
    request_id = uuid.uuid4().hex
    deadline = time.monotonic() + timeout + 2
    pipe.send({"kind": "call", "request": asdict(request), "timeout": timeout,
               "callback_request_id": request_id})
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not pipe.poll(remaining):
            raise NexusCallbackError("nexus_timeout")
        message = pipe.recv()
        if not isinstance(message, dict):
            raise NexusCallbackError("nexus_invalid_reply")
        if message.get("callback_request_id") != request_id:
            continue  # A late reply cannot satisfy the next callback.
        if message.get("callback_error"):
            raise NexusCallbackError(message["callback_error"])
        raw = message.get("reply")
        if raw is None:
            raise NexusCallbackError("nexus_unreachable")
        try:
            reply = P.Result(**raw)
        except (TypeError, ValueError):
            raise NexusCallbackError("nexus_invalid_reply") from None
        return validate_reply(request, reply)


_ACCOUNT_REJECTIONS = {
    "account_claim_reconcile_required": ("claim_outcome_unknown", "原账号认领只读核对，不重放"),
    "account_claim_unresolved": ("claim_outcome_unknown", "原槽位存在未知认领，不另领账号"),
    "resource_account_lease_held": ("account_occupied", "所需账号已被租用"),
    "account_queue_ahead": ("account_occupied", "所需账号正在为较早任务排队"),
    "resource_account_missing": ("no_eligible_account", "没有可用账号或原租约已失效"),
    "account_slot_already_bound": ("slot_conflict", "该账号槽位已绑定另一身份"),
    "account_slot_scope_mismatch": ("scope_mismatch", "该账号槽位的应用、平台或环境不匹配"),
    "account_scope_mismatch": ("scope_mismatch", "账号不属于本次应用或环境"),
    "account_requirements_invalid": ("invalid_requirements", "账号约束参数无效"),
    "account_slot_invalid": ("invalid_requirements", "账号槽位参数无效"),
    "resource_busy": ("resource_busy", "账号认领所需资源正被占用"),
    "resource_held_by_other_attempt": ("resource_busy", "认领所需资源被另一执行占用"),
    "write_safety_isolated": ("resource_isolated", "相关资源仍在写安全隔离中"),
    "resource_state_isolated": ("resource_isolated", "相关资源尚未解除隔离"),
    "resource_lease_expired": ("resource_isolated", "原资源租约已过期，需先核验停止状态"),
}


def _account_rejection(reply, run_id):
    data = reply.data or {}
    raw_code = data.get("reason_code") or reply.error
    code = raw_code if isinstance(raw_code, str) and raw_code in _ACCOUNT_REJECTIONS else "account_callback_rejected"
    category, summary = _ACCOUNT_REJECTIONS.get(code, ("account_request_rejected", "Nexus 拒绝了账号申请"))
    detail = data.get("reason_detail")
    detail = detail if isinstance(detail, dict) else {}
    facts = {"category": category, "automatic_replay_allowed": False}
    holder = detail.get("holder_run_id")
    if isinstance(holder, str) and holder:
        facts["holder_scope"] = "same_run" if holder == run_id else "other_run"
    if detail.get("dynamic_account_retry_candidate") is True:
        facts["dynamic_account_retry_candidate"] = True
    if type(detail.get("holder_isolated")) is bool:
        facts["holder_isolated"] = detail["holder_isolated"]
    if type(detail.get("retryable")) is bool:
        facts["resource_retryable"] = detail["retryable"]
    return summary, {"capability_id": "case.account", "code": code, "account_blocker": facts}


def call(case, capability: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
    from mino_scout.server_comm import protocol as P
    from mino_scout.runtime.script_contract import ScriptAbort

    account_call = capability == "case.account" or (capability == "script.callback" and params.get("op") == "account")
    recorder = getattr(case, "_recorder", None)
    if recorder is not None and not account_call and capability not in {"asset.list", "web_auth_get"}:
        # Persist intent before a callback whose effects have not been certified read-only.
        recorder.append("external/callback_intent", {"capability_id": capability})
    ask = getattr(case.core, "nexus_call", None)
    if not callable(ask):
        raise ScriptAbort("无法回调 Nexus", reason_code="nexus_unreachable", status="blocked")
    try:
        timeout = callback_budget(timeout)
    except NexusCallbackError as exc:
        raise ScriptAbort("Nexus 回调预算无效，尚未发送", reason_code=exc.code, status="blocked") from None
    request = P.Execute(
        run_id=case.run_id, step_idx=-1, sn=case._sn, capability_id=capability, platform=case._platform,
        params={"session_id": case.session_id, "node_id": getattr(case.core, "node_id", ""),
                **({"task_id": case._recorder.task_id, "attempt_id": case._recorder.attempt_id} if case._recorder else {}), **params},
        timeout_sec=timeout,
    )
    claim = ({key: params[key] for key in ("claim_request_id", "outer_request_id", "claim_ordinal")
              if key in params} if account_call else {})
    try:
        reply = ask(request, timeout)
    except Exception as exc:
        code = exc.code if isinstance(exc, NexusCallbackError) else "nexus_transport_error"
        raise ScriptAbort("Nexus 回调传输失败（未重试）", reason_code=code, status="blocked",
                          details={"nexus_error": {"capability_id": capability,
                                   "exception_type": type(exc).__name__, "outcome": "unknown", **claim}}) from None
    if reply is None:
        raise ScriptAbort("Nexus 回调未取得应答（结果未知，未重试）",
                          reason_code="nexus_unreachable", status="blocked",
                          details={"nexus_error": {"capability_id": capability, "outcome": "unknown", **claim}})
    try:
        validate_reply(request, reply)
    except NexusCallbackError as exc:
        raise ScriptAbort("Nexus 回调应答无效或身份不匹配", reason_code=exc.code, status="blocked",
                          details={"nexus_error": {"capability_id": capability, "outcome": "unknown", **claim}}) from None
    status = str(getattr(getattr(reply, "status", None), "value", getattr(reply, "status", "")) or "")
    if status != "pass":
        if account_call:
            summary, diagnostic = _account_rejection(reply, case.run_id)
            diagnostic.update(claim)
            raise ScriptAbort(summary, reason_code="nexus_rejected", status="blocked",
                              details={"nexus_error": diagnostic})
        from mino_scout.runtime.secret_redaction import sanitize

        reason = str(getattr(reply, "summary", "") or getattr(reply, "error", "") or "Nexus 没有接受这次回调")
        diagnostic = sanitize({
            "capability_id": capability,
            "operation": str(params.get("op") or "")[:80],
            "code": str(getattr(reply, "error", "") or "")[:80],
        })
        raise ScriptAbort(sanitize(reason)[:300], reason_code="nexus_rejected", status="blocked", details={"nexus_error": diagnostic})
    data = dict(getattr(reply, "data", None) or {})
    extra = getattr(reply, "extra", None)
    if isinstance(extra, dict):
        nested = extra.get("data")
        if isinstance(nested, dict):
            data = {**nested, **data}
    return data
