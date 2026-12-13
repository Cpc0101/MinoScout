"""One serialized formal script attempt. The entry point supplies the concrete Case factory."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import threading
import time
from typing import Any, Callable

from mino_scout.runtime import script_run_resources as resources
from mino_scout.runtime.script_contract import ActionResult, ScriptAbort, ScriptHalt, _build_matches
from mino_scout.runtime.script_hooks import _execute_hooks

_RUN_LOCK = threading.Lock()


def run(core, payload, root: Path, *, deadline: float, stop, case_factory: Callable) -> dict[str, Any]:
    """执行一份已经落盘的脚本包。异常留在返回值里。"""
    with _RUN_LOCK:
        from mino_scout.runtime.model_policy import declarations
        import ast
        purpose = "unclassified"
        try:
            purpose, _ = declarations(ast.parse((root / payload.script_path).read_text(encoding="utf-8")))
        except (ValueError, SyntaxError, OSError):
            pass
        recorder = getattr(core, "_recording", None)
        if recorder:
            recorder.store.update_metadata(recorder.task_id, recorder.attempt_id, {"run_purpose": purpose})
        started = time.time()
        result = _run_locked(core, payload, root, deadline=deadline, stop=stop, case_factory=case_factory)
        from datetime import datetime, timezone
        result.update(run_purpose=purpose, started_at=datetime.fromtimestamp(started, timezone.utc).isoformat(),
                      finished_at=datetime.now(timezone.utc).isoformat())
        return result


def _run_locked(core, payload, root: Path, *, deadline: float, stop, case_factory: Callable) -> dict[str, Any]:
    case = None
    try:
        origin = getattr(payload, "debug_origin", {})
        if origin:
            from mino_scout.runtime.workspaces import source_snapshot
            files, hashes, digest = source_snapshot(root)
            if origin.get('dependency_hashes'):
                from mino_scout.runtime.case_dependencies import dependency_snapshot
                _, hashes, digest = dependency_snapshot(files, payload.script_path)
            matched = (payload.script_path == origin["script_path"] and digest == origin["workspace_hash"]
                       and hashes.get(payload.script_path) == origin["script_hash"])
            recorder = getattr(core, "_recording", None)
            if recorder:
                recorder.append("debug/origin", {**origin, "revision": payload.revision, "matched": matched, "actual_workspace_hash": digest})
                recorder.store.update_metadata(recorder.task_id, recorder.attempt_id,
                    {"debug_origin": origin, "debug_origin_matched": matched})
            if not matched:
                raise ScriptAbort("正式源码与已验证调试版本不一致", reason_code="debug_version_mismatch", status="blocked")
        from mino_scout.runtime.account_literals import find_account_literals
        try:
            source_text = (root / str(payload.script_path)).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            source_text = ""
        hits = find_account_literals(source_text) if source_text else []
        if hits:
            line, kind = hits[0]
            label = {"email": "邮箱", "phone": "手机号", "password": "密码"}.get(kind, kind)
            raise ScriptAbort(
                f"脚本第 {line} 行硬编码了{label}，账号只能通过 case.nexus.account(...) 从 Nexus 号池租用；"
                "页面文案断言需保留字面量时在该行写 # account-literal-ok: 原因",
                reason_code="hardcoded_account_literal", status="blocked",
                details={"execution_started": "no", "phase": "admission", "line": line, "kind": kind},
            )
        resources.prepare_lane(payload)
        case = case_factory(core, payload, root, deadline=deadline, stop=stop)
        if getattr(payload, "revision", ""):
            case._report("checkout", ActionResult(ok=True, summary=f"脚本仓库提交 {payload.revision}", status="pass"), "scout", 0)
        from mino_scout.runtime.case_dependencies import admission_check
        case._admission = admission_check(root, payload.script_path)
        if case._recorder:
            case._recorder.append('run/admission', case._admission)
        if not case._admission['passed']:
            raise ScriptAbort('静态准入失败，修复脚本后再运行', reason_code='script_admission_failed', status='blocked')
        _execute_hooks(root, payload.script_path, case)
        _validate_case(case)
        return _report_outcome(case, {"status": "pass", "summary": "脚本执行完成且断言通过", "error": "", "reason_code": "", "touched": bool(case.touched),
                "execution_started": "yes" if case.touched else "no", "source_coverage": case._coverage(), **case.data.snapshot()})
    except ScriptHalt as exc:
        return _failure(exc, case)
    except ScriptAbort as exc:
        return _failure(exc, case)
    except Exception as exc:
        return _failure(ScriptAbort(f"{type(exc).__name__}: {exc}", reason_code="script_failed", status="blocked"), case)
    finally:
        resources.close_assets(case)


def _failure(exc: BaseException, case: Any | None) -> dict[str, Any]:
    details = getattr(exc, "details", {}) if isinstance(getattr(exc, "details", {}), dict) else {}
    explicit_started = str(details.get("execution_started") or "")
    execution_started = explicit_started if explicit_started in {"yes", "no", "unknown"} else (
        "yes" if case and case.touched else "no"
    )
    return _report_outcome(case, {
        "status": str(getattr(exc, "status", "") or ("cancelled" if getattr(exc, "reason_code", "") == "cancelled" else "fail")),
        "summary": str(exc)[:300],
        "error": str(exc)[:400],
        "reason_code": str(getattr(exc, "reason_code", "") or "script_failed"),
        "touched": execution_started != "no",
        "execution_started": execution_started,
        "failure_stage": str(details.get("phase") or ((case._failure_role or case._role) if case else "admission")),
        "failure_source_ref": case._failure_ref if case else "",
        "failure_title": case._failure_title if case else "",
        "resource_isolated": bool(details.get("resource_isolated")),
        "source_coverage": case._coverage() if case else {},
        **({"nexus_error": details["nexus_error"]} if isinstance(details.get("nexus_error"), dict) else {}),
        **(case.data.snapshot() if case and hasattr(case, "data") else {}),
    })


def _enforce_build(case, outcome):
    expected = str(getattr(case, "_expected_build", "") or "")
    if not expected or outcome.get("status") == "cancelled":
        return outcome
    actual = case._tested_build
    recorder = getattr(case, "_recorder", None)
    if recorder:
        actual = str(recorder.store.metadata(recorder.task_id, recorder.attempt_id).get("tested_build") or actual)
    if _build_matches(actual, expected):
        return outcome
    return {**outcome, "status": "blocked",
            "reason_code": "tested_build_mismatch" if actual else "tested_build_unverified",
            "summary": f"被测构建是 {actual or '未读取'}，要求 {expected}"}


def _report_outcome(case, outcome):
    if case is None:
        return outcome
    outcome = _enforce_build(case, outcome)
    outcome["inconclusive_steps"] = deepcopy(case._inconclusive_steps)
    if outcome.get("status") == "pass" and case._inconclusive_steps:
        outcome.update(status="blocked", reason_code="inconclusive", summary="步骤有未确认操作，不能判通过")
    resources.close_network(case, outcome)
    from mino_scout.runtime.execution_contract import evidence
    outcome['execution_evidence'] = evidence(case)
    outcome['execution_evidence']['network_capture_gaps'] = getattr(case, '_network_evidence_gaps', 0)
    outcome.update(case_body_started=case._case_body_started, contract_hash=case._contract_hash, source_text_hash=(case._execution_contract or {}).get('source_text_hash', ''), source_hash=case._source_hash)
    resources.flush_browser(case)
    from mino_scout.runtime.business_report import build_report
    assertions = case._assertions
    counts = {"total": len(assertions), "pass": sum(r["status"] == "pass" for r in assertions),
              "fail": sum(r["status"] == "fail" for r in assertions), "unknown": sum(r["status"] not in {"pass", "fail"} for r in assertions)}
    # The durable path builds the final report from full events at RecordStore.finish.
    # Legacy synchronous nodes still return a bounded business projection.
    meta = {"source_snapshot": case._source_snapshot, "source_hash": case._source_hash,
            "run_purpose": case._model_gate.run_purpose, "source_context": case._source_context,
            "contract_hash": case._contract_hash, "source_text_hash": (case._execution_contract or {}).get('source_text_hash', '')}
    outcome.update(assertions=counts, accepted_differences=list(case._accepted_differences),
                   test_report=build_report(meta, outcome, [(0, "assertion/result", r) for r in assertions]))
    usage = outcome["test_report"]["model_usage"]
    gate = case._model_gate
    usage.update(calls=gate.calls, llm_calls=sum(count for key, count in gate.by_rule.items() if key[0] == "llm"),
                 vlm_calls=sum(count for key, count in gate.by_rule.items() if key[0] == "vlm"), elapsed_ms=int(gate.elapsed_ms),
                 total_tokens=0 if not gate.calls else None, usage_complete=not bool(gate.calls))
    return outcome


def _validate_case(case, assertion_start=0, *, allow_observation_only=False):
    case._guard()
    for app in case._apps.values():
        app._ensure_build()
    if case._latched_error is not None:
        raise case._latched_error
    if any(r['status'] not in {'ready', 'complete', 'cleaned'} or r['cleanup_status'] not in {'not_started', 'complete'} for r in case._recipe_results.values()):
        raise ScriptAbort('准备、恢复或清理仍未完成，不能结束验证', reason_code='recipe_pending', status='blocked')
    if case._inconclusive_steps and not case.authoring:
        first = case._inconclusive_steps[0]
        raise ScriptAbort("步骤未确认：" + str(first.get("source_ref") or first.get("step_id") or "")
                          + " " + first["message"], reason_code="inconclusive", status="blocked")
    if not case._assertions[assertion_start:]:
        if allow_observation_only and case.authoring:
            return
        raise ScriptAbort("脚本没有有效断言；观察记录已保留", reason_code="assertion_missing", status="blocked")
    if case._admission.get('passed') and not case._debug:
        from mino_scout.runtime.case_dependencies import dependency_snapshot
        from mino_scout.runtime.workspaces import source_snapshot
        files, _, _ = source_snapshot(case.workspace)
        _, _, current = dependency_snapshot(files, case._script_path)
        if current != case._admission['scope_hash']:
            raise ScriptAbort('执行中代码或依赖已变更', reason_code='script_version_changed', status='blocked')
    missing = sorted(set(case._source_clauses) - case._covered)
    required = set((case._execution_contract or {}).get('knowledge', {}).get('required_refs', []))
    if required - case._knowledge_used:
        raise ScriptAbort('关键知识尚未落实到成功步骤或业务断言', reason_code='knowledge_coverage_missing', status='blocked')
    if missing:
        raise ScriptAbort("原文条目未覆盖：" + ", ".join(missing), reason_code="source_coverage_missing", status="blocked")
