"""One application action: admission, one dispatch, then result recording before propagation."""
from __future__ import annotations

import time
from typing import Any
import uuid

from mino_scout.runtime import script_evidence
from mino_scout.runtime.execution_boundary import ui_write
from mino_scout.runtime.script_contract import ActionResult, DeviceAction, ScriptAbort, ScriptHalt, _EXECUTOR

_HIDDEN = {"otp", "password", "text", "image_base64", "image", "secret", "token"}
_WEB_DEVICE_CAPABILITIES = {
    "read_web_auth": "auth_snapshot",
    "network_conditions_set": "network_conditions",
    "network_conditions_close": "network_conditions",
    "network_expect_register": "network_observation",
    "network_expect_wait": "network_observation",
    "network_expect_cancel": "network_observation",
    "read_browser_errors": "browser_errors",
    "read_web_environment": "locale_timezone",
    "set_page_time": "page_clock",
    "drag_control": "drag",
    "focus_element": "keyboard_focus",
    "check_focused": "keyboard_focus",
    "read_focused": "keyboard_focus",
    "key_down": "key_down",
    "key_up": "key_up",
    "set_clipboard": "clipboard",
    "read_clipboard": "clipboard",
    "assert_clipboard": "clipboard",
    "set_web_permission": "permissions",
    "set_geolocation": "geolocation",
    "reload_page": "navigation",
    "forward_page": "navigation",
    "navigate_page": "navigation",
    "open_tab": "navigation",
    "switch_tab": "navigation",
    "upload_file": "file_upload",
    "exec_script": "javascript_execution",
}


def guard_record_write(core, check, script_deadline=0):
    """Pause at a pre-write boundary until the parent validates the current lease."""
    from mino_scout.server_comm.nexus_link import NexusCallbackError

    connection = getattr(core, "_record_connection", None)
    changed = getattr(core, "_record_connection_changed", None)
    check()
    if ((connection is None or connection.is_set()) and (changed is None or not changed.is_set())):
        return
    wait_until = time.monotonic() + 60
    if script_deadline:
        wait_until = min(wait_until, script_deadline)
    revalidate = getattr(core, "_record_revalidate", None)
    details = {"phase": "admission", "execution_started": "no"}
    while True:
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            reason = "node_disconnected" if connection is not None and not connection.is_set() else "node_connection_revalidation_required"
            raise ScriptAbort("等待原执行占用重验超时，设备写操作尚未开始",
                              reason_code=reason, status="blocked", details={**details, "wait_timeout_sec": 60})
        check()
        if connection is not None and not connection.is_set():
            connection.wait(min(0.1, remaining))
            continue
        if callable(revalidate) and changed is not None:
            try:
                revalidate(min(10.0, remaining))
            except NexusCallbackError as exc:
                if exc.code not in {"nexus_disconnected", "nexus_unreachable", "nexus_timeout", "nexus_transport_error"}:
                    break
                time.sleep(min(0.1, max(0, wait_until - time.monotonic())))
                continue
            check()
            if not changed.is_set() and (connection is None or connection.is_set()):
                return
            if connection is not None and not connection.is_set():
                continue
        break
    raise ScriptAbort("连接身份或原执行占用未重新验证，禁止新增写操作",
                      reason_code="node_connection_revalidation_required", status="blocked", details=details)


def guard_write_connection(app):
    def check():
        app._guard()
        error = app._case._debug_write_error or app._case._latched_error
        if error:
            raise error

    try:
        guard_record_write(app.core, check, getattr(app._case, "deadline", 0))
    except ScriptAbort as exc:
        if exc.reason_code == "node_connection_revalidation_required":
            app._case._latched_error = app._case._latched_error or exc
        raise


def begin_action(app, capability: str, params: dict) -> None:
    app._seq += 1
    writing = ui_write(capability)
    if writing:
        app._current_control = params.get('_business_control', '')
    if writing and app._case._recipe_inspecting:
        raise ScriptAbort('配方 inspect 不允许写操作', reason_code='recipe_inspection_wrote', status='blocked')
    if writing:
        if capability not in {'install_app', 'uninstall_app'} and not (app._platform == 'web' and capability == 'launch_app'):
            app._ensure_build()
        script_evidence.invalidate_transient(app._case, app.key)
        if app._case._debug_write_error:
            raise app._case._debug_write_error
        if app._case._latched_error:
            raise app._case._latched_error
        if app._case.authoring:
            from mino_scout.runtime.investigation_progress import context_key
            progress = getattr(app._case, '_investigation_progress_blocks', {}).get(context_key(app._case))
            if progress:
                raise ScriptAbort('当前调查路径没有新事实，先执行只读观察或继续独立路径',
                    reason_code='investigation_no_progress', status='blocked',
                    details={'phase': 'admission', 'execution_started': 'no', 'investigation_progress': progress})
        app._guard_write_connection()
        app._shot = None
        app._observation_id = ""
        app._artifact_id = ""
    script_evidence.record_call(app, capability, params, writing=writing)


def execute(app, capability: str, params: dict[str, Any], extra: dict[str, Any] | None = None, *,
            allow_latched: bool = False, allow_failed: bool = False) -> ActionResult:
    if not allow_latched:
        app._guard()
    else:
        app._case._active_identity = app._web_identity()
    required = _WEB_DEVICE_CAPABILITIES.get(capability)
    if app._platform == "web" and capability == "launch_app" and (params.get("credential") or params.get("fresh_context")):
        required = "auth_snapshot"
    if app._platform == "web" and capability == "press_key":
        key = str(params.get("key") or "").strip().lower()
        if params.get("browser_back", True) is not False and key in {"back", "browser_back"}:
            required = "navigation"
    if required:
        app._case._require_web_capability(required)
    executor = app._require_channel()
    if not executor.supports(capability):
        raise ScriptAbort(f"{app._platform} 渠道不支持 {capability}", reason_code="declined")
    if ui_write(capability):
        app._guard_write_connection()
    # A build check in _begin_action can perform nested reads; revalidate before recording the intent.
    app._begin_action(capability, params)
    params.pop('_business_control', None)
    if ui_write(capability):
        app.touched = True
    action = DeviceAction(
        capability=capability, platform=app._platform, run_id=app.run_id, seq=app._seq,
        params=params, identity=app._web_identity(), resolve_device=app._device_ref,
        write_stopped=lambda: _write_stopped(app),
        web_observer_sink=app._web_observer_sink, network_guard=app._network_guard,
        stdout_artifact_sink=lambda full_text: script_evidence.save_stdout_artifact(app._case._recorder, full_text),
    )
    result, elapsed = app._case._driver.dispatch(executor, action)
    return _finish(app, capability, result, elapsed, extra, allow_failed=allow_failed)


def _write_stopped(app) -> bool:
    # A lease can change between admission and the executor's last pre-write check.
    if app._case._latched_error or app._case._debug_write_error:
        return True
    changed = getattr(app.core, "_record_connection_changed", None)
    if changed is not None and changed.is_set():
        return True
    connection = getattr(app.core, "_record_connection", None)
    return connection is not None and not connection.is_set()


def _finish(app, capability, result, elapsed, extra, *, allow_failed):
    status = str(getattr(result.status, "value", result.status) or "fail")
    raw = dict(result.raw_response or {})
    native_image = raw.pop("native_capture", None)
    image = None
    if native_image is not None and app._platform in {"mac", "win"}:
        try:
            image = app._case._driver.native_capture(native_image)
        except Exception:
            status = "blocked"
            raw["reason_code"] = "native_capture_invalid"
            raw["execution_control"] = {"stop_run": True, "reason_code": "native_capture_invalid",
                                        "resource_isolated": False, "stop_confirmed": False}
            image = None
        else:
            app._observation_id = "obs_" + uuid.uuid4().hex
            extra = {**dict(extra or {}), "observation_id": app._observation_id,
                     "capture_id": raw.get("capture_id"), "snapshot_id": raw.get("snapshot_id"),
                     "target": raw.get("target"), "capture_scope": "window"}
    action = ActionResult(ok=status == "pass", summary=str(result.summary or ""), status=status, data=_public(raw))
    control = raw.get("execution_control") if isinstance(raw.get("execution_control"), dict) else {}
    # Latch before persisting so a report error cannot erase an unknown write.
    if not action.ok and (not allow_failed or control.get("stop_run")):
        execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
        reason = str(raw.get("reason_code") or execution.get("reason_code") or "action_failed")
        app._case._latched_error = app._case._latched_error or ScriptAbort(
            action.summary or "设备动作失败", reason_code=reason, status=status,
            details={**control, "phase": "device", "execution_started": execution.get("execution_started", "unknown")})
    try:
        report = app._report(capability, action, str(result.executor_used or _EXECUTOR[app._platform]), elapsed,
                              image=image, extra=extra)
    except Exception as exc:
        if ui_write(capability):
            app._case._latched_error = app._case._latched_error or ScriptAbort(
                "动作结果记录失败，禁止继续写入", reason_code="action_report_failed", status="blocked",
                details={"execution_started": (raw.get("execution") if isinstance(raw.get("execution"), dict) else {}).get("execution_started", "unknown"),
                         "stop_run": True, "report_failed": True})
            raise app._case._latched_error from exc
        raise
    if image is not None:
        app._shot = image
        app._artifact_id = str((report or {}).get("artifact_id") or "")
    if capability == "get_app_version" and action.ok:
        _record_build(app, action)
    if not action.ok and not allow_failed:
        raw = action.data
        execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
        control = raw.get("execution_control") if isinstance(raw.get("execution_control"), dict) else {}
        reason = str(execution.get("reason_code") or raw.get("reason_code") or raw.get("error_kind") or "action_failed")
        if reason in {"cancelled", "script_timeout"}:
            raise ScriptHalt(action.summary or "网络等待已停止", reason_code=reason)
        error = ScriptAbort(action.summary or "设备动作失败", reason_code=reason,
                            status=status if status in {"fail", "blocked", "declined", "skipped"} else "fail",
                            details={**control, "phase": "device", "execution_started": execution.get("execution_started", "unknown")})
        app._case._latched_error = app._case._latched_error or error
        raise error
    return action


def _record_build(app, action):
    raw = action.data if isinstance(action.data, dict) else {}
    build = str(raw.get("version_name") or raw.get("version") or "").strip()
    code = raw.get("version_code")
    if build and code is not None and str(code).strip():
        build = f"{build} ({code})"
    primary = app.key == app._case.app_key or not app._case.app_key and app._app_id == app._case.app_id
    if primary:
        app._case._tested_build = build
    recorder = app._case._recorder
    if primary and build and recorder:
        recorder.store.update_metadata(recorder.task_id, recorder.attempt_id, {"tested_build": build})


def _public(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items() if str(key) not in _HIDDEN}
