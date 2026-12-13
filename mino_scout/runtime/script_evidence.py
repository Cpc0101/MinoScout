"""Record redacted intents and results; retain detached snapshots for later signal resolution."""
from __future__ import annotations

from copy import deepcopy
import hashlib
from typing import Any
import uuid

from mino_scout.runtime.execution_boundary import ui_write
from mino_scout.runtime.script_contract import ActionResult

# Eligible evidence and write classification answer different questions.
_OBSERVATION_CAPABILITIES = frozenset({
    "hierarchy", "screenshot", "ocr", "control_observe", "business_observe", "get_app_version",
    "read_url", "read_clipboard", "assert_clipboard", "check_focused", "read_focused",
    "read_web_auth", "read_web_environment", "read_browser_errors", "network_expect_wait",
})


def invalidate_transient(case, app_key: str) -> None:
    for observation in case._observations.values():
        if observation["app"] == app_key and observation.get("transient", True):
            observation["valid"] = False


def append_assertion(case, row: dict) -> None:
    case._assertions.append(row)
    if case._recorder:
        case._recorder.append("assertion/result", row)


def record_call(app, capability: str, params: dict, *, writing: bool) -> None:
    safe_params = {
        key: value
        for key, value in params.items()
        if key not in {"text", "expected_text", "script", "credential"}
    }
    if "credential" in params:
        safe_params["credential_configured"] = True
    if "text" in params:
        safe_params["text_length"] = len(str(params["text"]))
    if "expected_text" in params:
        expected = str(params["expected_text"])
        safe_params["expected_text_length"] = len(expected)
        safe_params["expected_text_sha256"] = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    if "script" in params:
        safe_params["script_sha256"] = hashlib.sha256(str(params["script"]).encode()).hexdigest()
    if app._case._recorder:
        app._case._recorder.append("tool/call", {"capability_id": capability, "params": safe_params,
            "action_seq": app._seq, "effect_class": "write" if writing else "read", "app": app.key,
            **app._web_identity(),
            "source_ref": app._case._source_ref, "source_hash": app._case._source_hash,
            "step_id": app._case._step_id, "role": app._case._role})


def save_stdout_artifact(recorder, full_text: str) -> dict[str, Any] | None:
    if recorder is None or not isinstance(full_text, str):
        return None
    from mino_scout.runtime.secret_redaction import sanitize
    redacted = str(sanitize(full_text))
    encoded = redacted.encode("utf-8", errors="replace")
    max_bytes = 4 * 1024 * 1024
    capped = len(encoded) > max_bytes
    if capped:
        encoded = encoded[:max_bytes]
    ref = dict(recorder.store.artifact(recorder.task_id, recorder.attempt_id, encoded, "text/plain; charset=utf-8"))
    if capped:
        ref["artifact_truncated"] = True
        ref["artifact_max_bytes"] = max_bytes
    return ref


def record_web_observation(app, event_type: str, data: dict):
    data = {**data, "phase": getattr(vars(app._case).get("flow"), "active", ""),
            "source_ref": app._case._source_ref,
            "debug_request_id": getattr(app._case, "_debug_request_id", "")}
    if app._case._recorder:
        app._case._recorder.append(event_type, {
            "app": app.key, "action_seq": app._seq, "step_id": app._case._step_id,
            "source_ref": app._case._source_ref, "source_hash": app._case._source_hash,
            "association": "timing_only", **data,
        })


def _failed_read_has_fact(capability: str, result: ActionResult) -> bool:
    # A failed focus/clipboard comparison can still prove the observed value.
    clipboard = result.data.get('clipboard')
    clipboard_actual = clipboard.get('actual') if isinstance(clipboard, dict) else None
    has_clipboard_fact = (isinstance(clipboard_actual, dict)
        and type(clipboard_actual.get('length')) is int and clipboard_actual['length'] >= 0
        and isinstance(clipboard_actual.get('sha256'), str) and len(clipboard_actual['sha256']) == 64
        and all(c in '0123456789abcdef' for c in clipboard_actual['sha256']))
    return (result.status == 'fail' and (
        capability == 'check_focused' and type(result.data.get('focused')) is bool
        or capability == 'assert_clipboard' and has_clipboard_fact))


def _index_result(case, app: str, capability: str, result: ActionResult, body: dict) -> None:
    writing = ui_write(capability)
    failed_fact = _failed_read_has_fact(capability, result)
    if (result.ok or failed_fact) and capability in _OBSERVATION_CAPABILITIES:
        observation_id = str(body.get('observation_id') or 'obs_' + uuid.uuid4().hex)
        body['observation_id'] = observation_id
        case._observations[observation_id] = {
            "app": app, "valid": True, "transient": capability != "network_expect_wait",
            "identity": deepcopy(case._active_identity), "serial": case._event_serial,
            "source_ref": case._source_ref, "object": deepcopy(body.get("observed_object")),
        }
        case._result_observations[id(result)] = {
            "result": result, "observation_id": observation_id, "app": app,
            "data": deepcopy(result.data), "object": deepcopy(body.get("observed_object")),
        }
        if app in case._apps:
            case._apps[app]._observation_id = observation_id
    if result.ok and writing:
        case._successful_actions.append({
            "capability": capability, "app": app, "source_ref": case._source_ref,
            "serial": case._event_serial, "identity": deepcopy(case._active_identity),
            "control": body.get("action_control", ""),
        })


def record_result(case, capability: str, result: ActionResult, executor: str, elapsed: int, image=None,
                  app: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    case._event_serial += 1
    body = {
        "capability_id": capability,
        "status": result.status,
        "summary": result.summary[:300],
        "error": "" if result.ok else result.summary[:300],
        "executor_used": executor,
        "elapsed_ms": int(elapsed),
        "action_seq": case._seq, "source_ref": case._source_ref, "source_hash": case._source_hash,
        "step_id": case._step_id, "data": result.data,
    }
    execution = result.data.get("execution") if isinstance(result.data.get("execution"), dict) else {}
    body["reason_code"] = str(execution.get("reason_code") or result.data.get("reason_code") or "")
    if app:
        body["app"] = app
    if extra:
        body.update(extra)
    if case._step is not None:
        body["case_step"] = case._step
        body["role"] = case._role
    if image is not None:
        if case._recorder:
            body.update(case._recorder.image(str(getattr(image, "image_base64", "") or ""), str(getattr(image, "image_mime", "") or "image/png")))
        else:
            body["image_base64"] = str(getattr(image, "image_base64", "") or "")
            body["image_mime"] = str(getattr(image, "image_mime", "") or "")
        body["width"] = int(getattr(image, "width", 0) or 0)
        body["height"] = int(getattr(image, "height", 0) or 0)
    if app:
        _index_result(case, app, capability, result, body)
    if case._recorder:
        case._recorder.append("tool/result", body)
    else:
        case._callback("script.session", {"op": "tool_result", "event_type": "tool/result", "event": body}, 20)
    return body
