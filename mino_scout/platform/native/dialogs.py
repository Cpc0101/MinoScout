"""Exact native owner/window/text/button matching, using captured AX/UIA tokens."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import time
from typing import Any

from mino_scout.executors.desktop import (
    DesktopUnavailable, action_evidence, application_matches, application_target,
    public_record, tool_payload,
)


def validate(contract: Any) -> dict[str, Any]:
    if not isinstance(contract, dict):
        raise DesktopUnavailable("原生弹窗需要明确契约")
    c = dict(contract)
    for field in ("owner_package", "window_title", "button_label", "button_role"):
        if not isinstance(c.get(field), str) or not c[field] or len(c[field]) > 1000:
            raise DesktopUnavailable(f"原生弹窗缺少有效 {field}")
    texts = c.get("expected_texts")
    if not isinstance(texts, list) or not 1 <= len(texts) <= 20 or any(
        not isinstance(s, str) or not s or len(s) > 4000 for s in texts
    ) or len(set(texts)) != len(texts):
        raise DesktopUnavailable("原生弹窗需要 1..20 条唯一精确文案")
    if c.get("window_id") is not None and (type(c["window_id"]) is not int or c["window_id"] <= 0):
        raise DesktopUnavailable("原生弹窗 window_id 必须为正整数")
    timeout = c.get("timeout_ms", 5000)
    if type(timeout) is not int or not 1000 <= timeout <= 10000:
        raise DesktopUnavailable("原生弹窗超时必须为 1000..10000 毫秒")
    c["timeout_ms"] = timeout
    return c


def handle(runtime: Any, sdk: Any, driver: Any, hint: dict[str, Any], run_id: str,
           contract: Any, *, guard: Any = None, write_stopped: Any = None) -> dict[str, Any]:
    c: dict[str, Any] = {}
    os_name = ""
    deadline = time.monotonic() + 10
    writing = False
    capture = None
    evidence: dict[str, Any] = {}

    def check(*, write: bool = False) -> None:
        if guard:
            guard()
        runtime._check(hint, run_id, mutate=write)
        if time.monotonic() >= deadline:
            raise DesktopUnavailable("原生弹窗操作超时", data={"reason_code": "native_dialog_timeout"})
        if write and write_stopped and write_stopped():
            raise DesktopUnavailable("连接或运行状态已改变，禁止原生写入", data={"reason_code": "native_write_stopped"})

    def owners() -> list[Any]:
        check()
        apps = runtime._await(driver.list_apps(sdk.ListAppsInput()))
        return [app for app in apps.apps if app.running and type(app.pid) is int and app.pid > 0
                and application_matches(app, c["owner_package"], os_name)]

    def windows(pid: int) -> list[dict[str, Any]]:
        check()
        result = runtime._await(driver.list_windows(sdk.ListWindowsInput(pid=pid, on_screen_only=False)))
        return [public_record(w) for w in result.windows]

    try:
        c = validate(contract)
        os_name = runtime.state()["os"]
        application_target(c["owner_package"], os_name)
        deadline = time.monotonic() + c["timeout_ms"] / 1000
        while True:
            matches = owners()
            if len(matches) > 1:
                raise DesktopUnavailable("原生弹窗 owner 进程不唯一")
            candidates = []
            if matches:
                pid = matches[0].pid
                candidates = [w for w in windows(pid) if w.get("pid") == pid and
                              type(w.get("window_id")) is int and w["window_id"] > 0 and
                              w.get("title") == c["window_title"] and w.get("is_on_screen") is True and
                              w.get("minimized") is not True and w.get("on_current_space") is not False and
                              (c.get("window_id") is None or w["window_id"] == c["window_id"])]
            if len(candidates) > 1:
                raise DesktopUnavailable("原生弹窗窗口不唯一")
            if candidates:
                window = candidates[0]
                break
            time.sleep(.025)
        target = {"kind": "window", "pid": pid, "window_id": window["window_id"]}
        check()
        result = runtime._await(driver.call_tool("get_window_state", json.dumps({
            "pid": pid, "window_id": window["window_id"], "session": run_id,
            "include_accessibility_tree": True, "include_screenshot": True,
            "display_only": False, "max_elements": 2000, "max_depth": 30,
            "timeout_ms": max(1, int((deadline-time.monotonic())*1000)),
        })))
        data = tool_payload(result)
        if result.is_error or result.degraded or data.get("pid") != pid or data.get("window_id") != window["window_id"]:
            raise DesktopUnavailable("无法确认原生弹窗观察身份或完整性")
        if not isinstance(data.get("capture_id"), str) or not data["capture_id"] or not isinstance(data.get("snapshot_id"), str) or not data["snapshot_id"]:
            raise DesktopUnavailable("原生弹窗缺少 capture/snapshot 身份")
        if data.get("screenshot_frame_valid") is False or not result.images:
            raise DesktopUnavailable("原生弹窗截图无效")
        image = result.images[0]
        from PIL import Image
        if not isinstance(image.data_base64, str) or len(image.data_base64) > 4 * ((20 * 1024 * 1024 + 2) // 3):
            raise DesktopUnavailable("原生弹窗图像过大或编码无效")
        raw = base64.b64decode(image.data_base64, validate=True)
        if len(raw) > 20 * 1024 * 1024:
            raise DesktopUnavailable("原生弹窗图像过大")
        with Image.open(io.BytesIO(raw)) as png:
            width, height = png.size
            if png.format != "PNG" or not 0 < width * height <= 4000000 or (data.get("screenshot_width"), data.get("screenshot_height")) != (width, height):
                raise DesktopUnavailable("原生弹窗图像尺寸或格式不符合契约")
            png.verify()
        with Image.open(io.BytesIO(raw)) as png:
            png.load()
        capture = {"ok": True, "source": "mac" if os_name == "macos" else "win",
                   "image_base64": image.data_base64, "image_mime": "image/png", "width": width, "height": height}
        evidence = {"target": target, "capture_id": data["capture_id"], "snapshot_id": data["snapshot_id"],
                    "image_sha256": hashlib.sha256(raw).hexdigest()}
        elements = data.get("elements")
        if (not isinstance(elements, list) or len(elements) >= 2000 or data.get("truncated") is True
                or data.get("elements_complete") is not True or data.get("degraded") is True
                or data.get("truncation_reason") or data.get("degraded_reason")):
            raise DesktopUnavailable("原生弹窗元素观察不完整或已降级")
        for field in ("element_count", "returned_element_count", "total_element_count"):
            count = data.get(field)
            if count is not None and (type(count) is not int or count != len(elements)):
                raise DesktopUnavailable("原生弹窗元素数量与完整观察不一致")
        if data.get("filtered_element_count") not in (None, 0):
            raise DesktopUnavailable("原生弹窗缺少有界结构化元素列表")
        labels = {e.get(k) for e in elements if isinstance(e, dict) and e.get("in_web_content") is not True
                  for k in ("label", "value") if isinstance(e.get(k), str)}
        if not set(c["expected_texts"]).issubset(labels):
            raise DesktopUnavailable("原生弹窗文案不匹配", data={"reason_code": "native_dialog_text_mismatch"})
        buttons = [e for e in elements if isinstance(e, dict) and e.get("in_web_content") is not True and
                   e.get("role") == c["button_role"] and e.get("label") == c["button_label"]]
        if len(buttons) != 1 or buttons[0].get("enabled") is not True or not isinstance(buttons[0].get("element_token"), str) or not buttons[0]["element_token"]:
            raise DesktopUnavailable("原生弹窗按钮缺失、多义、禁用或无 token")
        current = owners()
        if len(current) != 1 or current[0].pid != pid or not any(w.get("window_id") == window["window_id"] and
            w.get("pid") == pid and w.get("title") == c["window_title"] and w.get("is_on_screen") is True and
            w.get("minimized") is not True and w.get("on_current_space") is not False for w in windows(pid)):
            raise DesktopUnavailable("原生弹窗 owner/window 在写前变化")
        check(write=True)
        runtime._observations.pop(run_id, None)
        runtime._clear_focus(run_id)
        writing = True
        clicked = runtime._await(driver.click(sdk.ClickInput(
            target=sdk.ActionTarget.WINDOW(pid=pid, window_id=window["window_id"]),
            position=sdk.ClickPosition.ELEMENT(buttons[0]["element_token"]),
            delivery_mode=sdk.InputDeliveryMode.FOREGROUND, session=run_id,
            button=None, count=1,
        )))
        action = action_evidence(clicked)
        if getattr(clicked, "is_error", False) or action.get("effect") in {"refused", "partial", "suspected_noop"}:
            raise DesktopUnavailable("原生驱动未完成弹窗按钮操作", data={"cua_action": action})
        while True:
            current = owners()
            if len(current) != 1 or current[0].pid != pid:
                raise DesktopUnavailable("原生弹窗 owner 进程消失或替换，不能确认按钮结果")
            if not any(w.get("window_id") == window["window_id"] for w in windows(pid)):
                check()
                return {**evidence, "native_capture": capture, "cua_action": action,
                        "dialog_closed_verified": True, "permission_verified": False,
                        "owner_package": c["owner_package"], "session_generation": hint["session_generation"],
                        "execution": {"execution_started": "yes", "phase": "completed", "source": "desktop.native_dialog.v1"}}
            time.sleep(.025)
    except Exception as exc:
        details = dict(exc.data) if isinstance(exc, DesktopUnavailable) else dict(getattr(exc, "details", {}) or {})
        if getattr(exc, "reason_code", None):
            details.setdefault("reason_code", exc.reason_code)
        reason = str(details.get("reason_code") or ("native_write_outcome_unknown" if writing else "native_dialog_preflight_failed"))
        details.update(evidence)
        details.update(reason_code=reason, execution={"execution_started": "unknown" if writing else "no",
                       "phase": "executor" if writing else "preflight", "reason_code": reason})
        if capture:
            details["native_capture"] = capture
        if writing:
            details["execution_control"] = {"stop_run": True, "resource_isolated": True,
                "stop_confirmed": False, "reason_code": reason}
            runtime._disabled = True
            runtime._observations.clear()
            runtime._targets.clear()
            runtime._clear_focus()
        raise DesktopUnavailable("原生弹窗操作未完成", data=details) from exc
