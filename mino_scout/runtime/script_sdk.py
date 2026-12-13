"""Step scopes and case.scout / case.nexus; discovery inspects the same classes scripts use."""
from __future__ import annotations

import difflib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

from mino_scout.runtime.script_contract import ActionResult, ScriptAbort

if TYPE_CHECKING:
    from mino_scout.runtime.script_exec import Case


def _public_names(obj: Any) -> list[str]:
    """这个对象上能用的公开方法名，报错时给出来。"""
    names: list[str] = []
    for name in dir(type(obj)):
        if name.startswith("_") or name in {"core", "nexus", "scout"}:
            continue
        attr = getattr(obj, name, None)
        if callable(attr):
            names.append(name)
    return sorted(set(names))


def _unknown(owner: str, name: str, available: list[str], hint: str = "") -> ScriptAbort:
    """写错属性名时给出相近的名字和可用列表，而不是干巴巴一句报错。"""
    close = difflib.get_close_matches(str(name or ""), list(available or []), n=3, cutoff=0.4)
    bits = [f"{owner} 上没有 {name}"]
    if close:
        bits.append("最相近的是 " + "、".join(close))
    if available:
        bits.append("可用：" + "、".join(sorted(set(available))))
    text = "；".join(bits)
    if hint:
        text += hint
    return ScriptAbort(text, reason_code="method_unknown")


class _Scope:
    def __init__(self, case: "Case", number: "int | str", role: str, source_ref: str = "", obligation: str = ""):
        self._case = case
        self._number = number
        self._role = role
        self._source_ref = str(source_ref or "")
        self._obligation = str(obligation or "")

    def _body(self, **extra: Any) -> dict[str, Any]:
        key = "title" if isinstance(self._number, str) else "number"
        return {"op": "step", "role": self._role, key: self._number,
                "source_ref": self._source_ref, "obligation": self._obligation, "step_id": self._step_id, **extra}

    def __enter__(self) -> "Case":
        self._case._guard()
        if self._source_ref and self._case._source_clauses and self._source_ref not in self._case._source_clauses:
            raise ScriptAbort("source_ref 不在用例原文中", reason_code="source_ref_unknown", status="blocked")
        if self._source_ref in self._case._source_roles and self._case._source_roles[self._source_ref] != self._role:
            raise ScriptAbort("source_ref 的原文类型与步骤不符", reason_code="source_ref_role_mismatch", status="blocked")
        if self._obligation and self._obligation not in {r['id'] for r in self._case._obligations.get(self._source_ref, [])}:
            raise ScriptAbort('obligation 不属于该原文预期', reason_code='obligation_invalid', status='blocked')
        self._previous_obligation = self._case._obligation
        self._case._obligation = self._obligation
        self._start_actions = len(self._case._successful_actions)
        self._start_inconclusive = len(self._case._inconclusive_steps)
        self._previous = (self._case._step, self._case._role, self._case._source_ref, self._case._step_id)
        self._start_assertions = len(self._case._assertions)
        self._start_error = self._case._latched_error
        self._step_id = "step_" + uuid.uuid4().hex
        self._case._step = self._number
        self._case._role = self._role
        self._case._source_ref = self._source_ref
        self._case._step_id = self._step_id
        self._case._callback("script.callback", self._body(action="enter"), 15)
        return self._case

    def __exit__(self, exc_type, exc, tb) -> bool:
        latched = self._case._latched_error is not self._start_error
        empty = exc_type is None and not latched and self._role == "check" and len(self._case._assertions) == self._start_assertions
        assertions = self._case._assertions[self._start_assertions:]
        page_only = (exc_type is None and not latched and bool(assertions)
                     and all(row.get("status") == "pass" for row in assertions)
                     and self._case._source_roles.get(self._source_ref) == "check"
                     and all(row.get("assertion_kind") == "page_identity" or row.get("checker") == "on_page"
                             for row in assertions))
        no_action = (exc_type is None and not latched and self._role in {'prep', 'do'}
                     and self._source_ref and len(self._case._successful_actions) == self._start_actions
                     and (self._role == 'do' or not assertions))
        performed = {a['capability'] for a in self._case._successful_actions[self._start_actions:]}
        missing_actions = set(self._case._action_mapping.get(self._source_ref, [])) - performed
        inconclusive = (self._case.authoring and self._role != "check" and exc_type is None and not latched
                        and all(row["status"] == "pass" for row in assertions)
                        and len(self._case._inconclusive_steps) > self._start_inconclusive)
        invalid_check = 'action_coverage_missing' if missing_actions and exc_type is None and not latched else "check_empty" if empty else "check_page_only" if page_only else 'step_empty' if no_action else ""
        if inconclusive:
            invalid_check = ""
        failed = exc_type is not None or bool(invalid_check) or latched or any(row["status"] != "pass" for row in assertions)
        if failed:
            self._case._failure_role = self._case._failure_role or self._role
            self._case._failure_ref = self._case._failure_ref or self._source_ref
            self._case._failure_title = self._case._failure_title or str(self._number)
        if exc_type is not None and isinstance(exc, Exception):
            self._case._latched_error = self._case._latched_error or (
                exc if isinstance(exc, ScriptAbort) else ScriptAbort(str(exc), reason_code="script_failed"))
        try:
            error = self._case._latched_error if latched else exc
            self._case._callback("script.callback", self._body(action="leave", failed=failed or inconclusive,
                status="blocked" if inconclusive or invalid_check or any(row["status"] == "unknown" for row in assertions) else
                       str(getattr(error, "status", "fail")) if failed else "pass",
                reason_code="inconclusive" if inconclusive else invalid_check or str(getattr(error, "reason_code", "") or "")), 15)
            if not failed and not inconclusive and self._source_ref:
                if self._role != 'check' or all(r['id'] in self._case._obligations_covered for r in self._case._obligations.get(self._source_ref, [])):
                    self._case._covered.add(self._source_ref)
                if not self._case._execution_contract or not self._case._execution_contract.get('verification_plan'):
                    if self._role == 'check' and any(r.get('assertion_kind') == 'business' for r in assertions):
                        self._case._knowledge_used.update(self._case._knowledge_mapping.get(self._source_ref, []))
            if invalid_check:
                error = ScriptAbort("原文操作未执行映射的 capability：" + ", ".join(sorted(missing_actions)) if missing_actions else "check 中没有执行有效断言" if empty else "步骤没有执行真实动作／前置核验" if no_action else "页面到达不能代替原文业务预期，请补充业务断言",
                                    reason_code=invalid_check, status="blocked")
                self._case._latched_error = self._case._latched_error or error
                raise error
        except Exception:
            if exc_type is None:
                raise
        finally:
            self._case._obligation = self._previous_obligation
            self._case._step, self._case._role, self._case._source_ref, self._case._step_id = self._previous
        return False


class _Scout:
    """本机能力。不绑定设备，不需要实例化。"""

    def __init__(self, case: "Case"):
        self._case = case

    def __getattr__(self, name: str):
        raise _unknown("case.scout", name, _public_names(self),
                       "；设备动作使用 app，步骤与账号租用使用 case.nexus")

    def wait(self, ms: int) -> ActionResult:
        from mino_scout.platform.scout.run import wait

        return wait(self._case, ms)

    def otp_request(self, account=None):
        """发码前捕获邮箱边界；固定验证码无需邮箱，返回 None。"""
        from mino_scout.server_comm.callbacks import otp_request

        return otp_request(self._case, account)

    def otp_status(self, *, request=None) -> dict:
        """只读已有请求进度；不准备新请求、不访问邮箱、不消费验证码。"""
        from mino_scout.server_comm.callbacks import otp_status

        return otp_status(self._case, request=request)

    def otp(self, account, *, request=None) -> str:
        """取验证码：账号自带码 → Nexus 登录策略 → 旧脚本仓固定码 → 人工。"""
        from mino_scout.server_comm.callbacks import otp

        return otp(self._case, account, request=request)

    def otp_mail(self, *, slot: str = "default", request=None) -> str:
        from mino_scout.server_comm.callbacks import otp_mail

        return otp_mail(self._case, slot=slot, request=request)

    def llm(self, prompt: str, text: str = "", schema: dict | None = None) -> Any:
        from mino_scout.server_comm.callbacks import llm

        return llm(self._case, prompt, text=text, schema=schema)


class _Nexus:
    """写入 Nexus 的能力。不绑定设备，不需要实例化。"""

    def __init__(self, case: "Case"):
        self._case = case

    def __getattr__(self, name: str):
        raise _unknown("case.nexus", name, _public_names(self),
                       "；本机等待与验证码使用 case.scout，不是 case.nexus.scout")

    def prep(self, number: int | str, source_ref: str = "") -> _Scope:
        from mino_scout.platform.scout.run import prep

        return prep(self._case, number, source_ref=source_ref)

    def do(self, number: int | str, source_ref: str = "") -> _Scope:
        from mino_scout.platform.scout.run import do

        return do(self._case, number, source_ref=source_ref)

    def check(self, number: int | str, source_ref: str = "", *, obligation: str = "") -> _Scope:
        return _Scope(self._case, number, 'check', source_ref, obligation)

    def account(
        self,
        requirements: dict | None = None,
        prefer: list | None = None,
        data_need: str | None = None,
        data_requirements: list | None = None,
        *,
        slot: str = "default",
        app_id: str | None = None,
        platform: str | None = None,
        account_id: str | None = None,
    ) -> SimpleNamespace:
        from mino_scout.server_comm.callbacks import account

        result = account(
            self._case,
            requirements=requirements,
            prefer=prefer,
            data_need=data_need,
            data_requirements=data_requirements,
            slot=slot,
            app_id=app_id,
            platform=platform,
            account_id=account_id,
        )
        accounts = getattr(self._case, "_accounts_by_slot", None)
        if isinstance(accounts, dict):
            accounts[str(getattr(result, "slot", "") or slot)] = result
        return result

    def observed(self, result: ActionResult, path: str = "value") -> ActionResult:
        return self._case._observed_result(result, path)

    def assert_equal(self, actual: Any, expected: Any, message: str = "", *, observation: ActionResult | None = None) -> None:
        self._case._guard()
        signal = actual if isinstance(actual, ActionResult) else observation
        value, record = self._case._signal(signal)
        if observation is not None and (type(actual) is not type(value) or actual != value):
            raise ScriptAbort('actual 与真实观察不一致', reason_code='observation_value_mismatch', status='blocked')
        passed = type(value) is type(expected) and value == expected
        self._case._assert('equal', 'pass' if passed else 'fail', expected=expected, actual=value,
                           observation_id=record['observation_id'], app=record['app'], message=message, _observed_object=record.get('object'))
        if not passed:
            raise self._case._latched_error

    def fact(self, actual: Any, expected: Any, message: str = "", *, observation: ActionResult | None = None) -> None:
        if actual is None:
            raise ScriptAbort('没有可核对的真实事实', reason_code='fact_unavailable', status='blocked')
        return self.assert_equal(actual, expected, message or '界面外事实不符', observation=observation)

    def note(self, *messages: str, **fields: Any) -> None:
        from mino_scout.server_comm.callbacks import note

        return note(self._case, *messages, **fields)

    def blocked(self, message: str, *, reason_code: str = "prerequisite_unavailable",
                details: dict | None = None) -> None:
        """前置不成立时显式中止：结果是 blocked，不是 pass，也不是 fail。"""
        if self._case._debug_write_error or self._case._latched_error:
            raise self._case._debug_write_error or self._case._latched_error
        self._case._guard()
        error = ScriptAbort(
            str(message or "前置条件不成立"),
            reason_code=str(reason_code or "prerequisite_unavailable"),
            status="blocked",
            details=details,
        )
        self._case._latched_error = self._case._latched_error or error
        raise self._case._latched_error

    def inconclusive(self, message: str, *, details: dict | None = None) -> None:
        case = self._case
        if case._debug_write_error or case._latched_error:
            raise case._debug_write_error or case._latched_error
        case._guard()
        if case._role == "check":
            error = ScriptAbort("断言不能降级为 inconclusive", reason_code="assertion_downgrade_denied", status="blocked")
            case._latched_error = error
            raise error
        from mino_scout.runtime.note_payload import note_payload
        from mino_scout.runtime.records import scrub
        fields = note_payload(str(message)[:500], details or {})["fields"]
        if len(case._inconclusive_steps) >= 100:
            raise ScriptAbort("软失败记录超过上限", reason_code="inconclusive", status="blocked")
        item = scrub({"step_id": case._step_id, "source_ref": case._source_ref,
                      "role": case._role, "message": str(message)[:500], "details": fields})
        case._inconclusive_steps.append(item)
        if case._recorder:
            case._recorder.append("step/inconclusive", item)
        if not case.authoring:
            error = ScriptAbort(str(message), reason_code="inconclusive", status="blocked", details=fields)
            case._latched_error = error
            raise error

    def fail(self, message: str) -> None:
        from mino_scout.platform.scout.run import fail

        return fail(self._case, message)
