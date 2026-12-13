"""Single-use, case-local mailbox boundaries. No credentials or message bodies in receipts."""
from __future__ import annotations

import time


def _rpc(case):
    from mino_scout.plugins.mail_otp import MailOtpError
    call = getattr(case.core, "_mail_rpc", None)
    if not callable(call):
        raise MailOtpError("otp_broker_unavailable")
    return call


def available(case, account):
    from mino_scout.plugins.mail_otp import MailOtpError
    try:
        return (_rpc(case)("mail.available", {"account_id": str(account or "")},
                           deadline=time.monotonic() + 3).get("available") is True)
    except MailOtpError:
        return False


def settings(case, policy, recipient):
    from mino_scout.runtime.script_contract import ScriptAbort

    case._guard()
    recipient = str(recipient or "").strip()
    if not recipient:
        raise ScriptAbort("邮箱取码缺少本次账号的收件地址", reason_code="otp_recipient_required", status="blocked")
    return {"to_address": recipient, "inbox_address": "", "imap_host": ""}


def _cancel(case, request):
    try:
        _rpc(case)("mail.cancel", {"request": request}, deadline=time.monotonic() + 1)
    except Exception:
        pass


def prepare_boundary(case, *, account_id, end, expires, progress):
    from mino_scout.server_comm.mail_ipc import await_receipt
    invoke = _rpc(case)
    request = invoke("mail.prepare", {"account_id": str(account_id or ""), "until": end, "expires": expires},
                     deadline=min(end, time.monotonic() + 3))["request"]
    ready = await_receipt(invoke, request, end=end, check=case._guard, progress=progress, preparing=True)
    return request, ready


def wait_code(case, *, account_id, request, end, progress, diagnostics):
    from mino_scout.server_comm.mail_ipc import await_receipt
    invoke = _rpc(case)
    try:
        invoke("mail.start", {"account_id": str(account_id or ""), "request": request, "until": end},
               deadline=min(end, time.monotonic() + 3))
    except BaseException:
        _cancel(case, request)
        raise
    return await_receipt(invoke, request, end=end, check=case._guard, progress=progress, diagnostics=diagnostics)


def _scope(config, account_id):
    return (str(account_id or ""), *(config[key].lower() for key in ("imap_host", "inbox_address", "to_address")))


def prepare(case, policy, recipient, account_id=""):
    from copy import deepcopy
    from mino_scout.plugins.mail_otp import MailOtpError
    from mino_scout.runtime.script_contract import ScriptAbort
    from mino_scout.server_comm.otp_progress import case_lock, Progress

    config = settings(case, policy, recipient)
    scope = _scope(config, account_id)
    mailbox = scope[1:]
    with case_lock(case):
        if mailbox in case._otp_active:
            raise ScriptAbort("该邮箱请求正在准备或取码；请读取已有进度，不要并行取码",
                              reason_code="otp_request_in_progress", status="blocked")
        case._otp_active.add(mailbox)
        invalidated = [key for key, value in case._otp_requests.items()
                       if value["scope"][1:] == mailbox or value["expires"] <= time.monotonic()]
        for key in invalidated:
            case._otp_requests.pop(key)
    for key in invalidated:
        _cancel(case, key)
    end = time.monotonic() + 15
    if case.deadline:
        end = min(end, case.deadline)
    progress = Progress(case, state='preparing', deadline=end).start()
    request = None
    try:
        expires = case.deadline if case.deadline else time.monotonic() + 90
        request, expires = prepare_boundary(case, account_id=account_id, end=end, expires=expires, progress=progress.stats)
        case._guard()
        with case_lock(case):
            case._otp_requests[request] = {"scope": scope, "policy": deepcopy(policy), "expires": expires}
        progress.bind(request)
        progress.deadline = expires
        progress.finish('prepared')
        return request
    except BaseException as exc:
        if request is not None:
            _cancel(case, request)
        reason = getattr(exc, 'reason_code', '') or (str(exc) if isinstance(exc, MailOtpError) else '')
        progress.finish('cancelled' if reason == 'cancelled' else 'timed_out' if reason == 'script_timeout' else 'blocked', reason)
        if isinstance(exc, MailOtpError):
            raise ScriptAbort(str(exc), reason_code="otp_environment_unavailable", status="blocked") from None
        raise
    finally:
        with case_lock(case):
            case._otp_active.discard(mailbox)


def consume(case, policy, recipient, account_id, request):
    from mino_scout.runtime.script_contract import ScriptAbort
    from mino_scout.server_comm.otp_progress import case_lock

    case._guard()
    if request is None:
        raise ScriptAbort("请在发送验证码前调用 case.scout.otp_request(account)，取码时传 request=返回值",
                          reason_code="otp_request_required", status="blocked")
    if not isinstance(request, str):
        raise ScriptAbort("验证码请求不存在、已使用或不属于当前执行", reason_code="otp_request_invalid", status="blocked")
    # Reject missing tokens before reading credentials; serialize check+pop.
    with case_lock(case):
        if request not in case._otp_requests:
            raise ScriptAbort("验证码请求不存在、已使用或不属于当前执行", reason_code="otp_request_invalid", status="blocked")
        config = settings(case, policy, recipient)
        state = case._otp_requests[request]
        if time.monotonic() >= state["expires"]:
            case._otp_requests.pop(request)
            _cancel(case, request)
            raise ScriptAbort("验证码请求已过期，请重新建立请求后发码", reason_code="otp_request_expired", status="blocked")
        if state["scope"] != _scope(config, account_id) or state["policy"] != policy:
            raise ScriptAbort("验证码请求的账号、收件邮箱或策略已变化", reason_code="otp_request_mismatch", status="blocked")
        mailbox = state["scope"][1:]
        if mailbox in case._otp_active:
            raise ScriptAbort("该邮箱已有正在执行的请求，请读取已有进度", reason_code="otp_request_in_progress", status="blocked")
        case._otp_active.add(mailbox)
        case._otp_requests.pop(request)
        return config, state


def finish(case, window):
    from mino_scout.server_comm.otp_progress import case_lock
    with case_lock(case):
        case._otp_active.discard(window["scope"][1:])
