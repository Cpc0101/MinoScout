"""Use the worker's existing typed local endpoint; requests never contain credentials."""
from __future__ import annotations

import threading
import time

from mino_scout.plugins.mail_broker import BROKER, _address, _deadline, _filters
from mino_scout.plugins.mail_otp import MailOtpError

_SCOPE_INVALID = "otp_request_invalid"
OPS = {"mail.available", "mail.prepare", "mail.start", "mail.status", "mail.cancel"}


class JobMail:
    def __init__(self, core, *, owner, origin, run_id, task_id, attempt_id, live):
        self.core, self.owner, self.origin = core, owner, origin
        self.run_id, self.task_id, self.attempt_id = run_id, task_id, attempt_id
        self._job_live = live
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._accounts = {}
        self._last = ""
        self._requests = {}
        self._scope = object()

    def _live(self):
        return not self._closed.is_set() and self._job_live()

    def note_account(self, request, reply):
        if (request.capability_id not in {"script.callback", "case.account"} or request.params.get("op") != "account"
                or (request.run_id, request.params.get("task_id"), request.params.get("attempt_id"))
                != (self.run_id, self.task_id, self.attempt_id)):
            return
        from mino_scout.server_comm.nexus_link import validate_reply
        try:
            reply = validate_reply(request, reply)
        except Exception:
            return
        if getattr(reply.status, "value", reply.status) != "pass":
            return
        data = reply.data or {}
        account_id, address = data.get("id") or data.get("account_id"), data.get("email")
        policy = data.get("login_policy")
        if not isinstance(account_id, str) or not 0 < len(account_id) <= 320 or not _address(address):
            return
        policy = policy if isinstance(policy, dict) else {}
        policy = {key: value for key, value in policy.items() if value is not None}
        with self._lock:
            if not self._live():
                return
            if len(self._accounts) >= 32 and account_id not in self._accounts:
                return
            try:
                selector = _filters(address, policy.get("otp_from_allowlist", []), policy.get("otp_subject_contains", ""),
                                    policy.get("otp_poll_interval_ms", 200))
                inbox = policy.get("otp_inbox_address", "")
                wait = policy.get("otp_max_wait_ms", 30_000)
                mode = policy.get("otp_mode", "auto")
                mode = mode.strip().lower() if isinstance(mode, str) else None
                if ((inbox and not _address(inbox)) or type(wait) is not int or not 1 <= wait <= 90_000
                        or mode not in {"auto", "gmail"} or data.get("otp") or policy.get("otp_fixed")):
                    return
            except (MailOtpError, TypeError):
                return
            self._accounts[account_id] = (selector, inbox, wait)
            self._last = account_id

    def _account(self, account_id):
        if not isinstance(account_id, str) or len(account_id) > 320:
            raise MailOtpError(_SCOPE_INVALID)
        with self._lock:
            account_id = account_id or self._last
            account = self._accounts.get(account_id)
        if account is None:
            raise MailOtpError("otp_environment_unavailable")
        return account_id, account

    def dispatch(self, op, args, deadline):
        if not isinstance(args, dict) or not _deadline(deadline) or time.monotonic() >= deadline:
            raise MailOtpError(_SCOPE_INVALID)
        if not self._live():
            raise MailOtpError("otp_wait_stopped")
        try:
            availability = op == "mail.available" and set(args) == {"account_id"}
            prepare = (op == "mail.prepare" and set(args) == {"account_id", "until", "expires"}
                       and _deadline(args["until"]) and _deadline(args["expires"]))
            if availability or prepare:
                account_id, (filters, inbox, _) = self._account(args["account_id"])
                box = BROKER.configured(self.core, owner=self.owner, origin=self.origin, override=inbox)
                if availability:
                    return {"available": True}
                # Prepare timeout and post-prepare token TTL are independent.
                now = time.monotonic()
                expires = min(args["expires"], now + 90.0)
                with self._lock:
                    self._requests = {key: val for key, val in self._requests.items() if val[1] > now}
                    if expires <= now:
                        raise MailOtpError("otp_prepare_timeout")
                    if len(self._requests) >= 16:
                        raise MailOtpError("otp_broker_capacity")
                    token = BROKER.submit(box, self._scope, filters=filters,
                                          deadline=min(args["until"], now + 15), live=self._live,
                                          prepare=True, expires=expires)
                    self._requests[token] = (account_id, expires)
                return {"request": token}
            if op == "mail.start" and set(args) == {"request", "account_id", "until"} and _deadline(args["until"]):
                account_id, (filters, _, max_wait_ms) = self._account(args["account_id"])
                token = args["request"]
                if not isinstance(token, str):
                    raise MailOtpError(_SCOPE_INVALID)
                with self._lock:
                    if self._requests.get(token, (None,))[0] != account_id:
                        raise MailOtpError(_SCOPE_INVALID)
                    BROKER.start(self._scope, token, args["until"], max_wait_ms / 1000, expected_filters=filters)
                return {"started": True}
            if op == "mail.status" and set(args) == {"request"}:
                result = BROKER.poll(self._scope, args["request"])
                if result["state"] == "finished":
                    with self._lock:
                        self._requests.pop(args["request"], None)
                return result
            if op == "mail.cancel" and set(args) == {"request"}:
                BROKER.cancel(self._scope, args["request"])
                with self._lock:
                    self._requests.pop(args["request"], None)
                return {"cancelled": True}
        except MailOtpError as exc:
            if op == "mail.available" and str(exc) == "otp_environment_unavailable":
                return {"available": False}
            raise
        raise MailOtpError(_SCOPE_INVALID)

    def close(self):
        self._closed.set()
        BROKER.close_scope(self._scope)
        with self._lock:
            self._accounts.clear()
            self._requests.clear()
            self._last = ""


def client(call):
    """Map typed pipe failures to the finite OTP diagnostic vocabulary."""
    from mino_scout.platform.android.u2_broker import UiAutomationFault
    from mino_scout.server_comm.otp_progress import _ERRORS

    def invoke(op, params, *, deadline):
        try:
            return call(op, params, deadline=deadline)
        except UiAutomationFault as exc:
            raise MailOtpError(exc.code if exc.code in _ERRORS else "otp_broker_unavailable") from None
    return invoke


def await_receipt(invoke, token, *, end, check, progress=None, diagnostics=None, preparing=False):
    """Poll only local parent memory. IMAP cadence is independent of this loop."""
    try:
        while time.monotonic() < end:
            check()
            reply = invoke("mail.status", {"request": token}, deadline=min(end, time.monotonic() + 2))
            if progress is not None:
                progress.update({k: reply[k] for k in ("polls", "messages", "matched", "phase") if k in reply})
            if diagnostics is not None:
                diagnostics.update({k: reply[k] for k in ("connection_attempts", "reconnects", "error_code", "phase") if k in reply})
            state = reply.get("state")
            if state == "finished":
                check()
                if "error" in reply:
                    raise MailOtpError(reply["error"])
                if preparing or "code" not in reply or time.monotonic() >= end:
                    raise MailOtpError("otp_prepare_timeout" if preparing else "otp_mail_not_received")
                return reply.pop("code")
            if preparing and state == "prepared":
                check()
                return reply["expires"]
            time.sleep(min(.2, max(0, end - time.monotonic())))
        raise MailOtpError("otp_prepare_timeout" if preparing else "otp_mail_not_received")
    except BaseException:
        try:
            invoke("mail.cancel", {"request": token}, deadline=time.monotonic() + 1)
        except Exception:
            pass
        raise
