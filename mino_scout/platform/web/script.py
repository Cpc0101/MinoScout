"""Web 用例脚本里的定位和页面动作。"""
from __future__ import annotations

from typing import Any
import uuid


def observe_control(app, selector):
    """Read exact CSS/test-id facts through the existing browser lane."""
    from mino_scout.platform.web.playwright_hub import get_hub
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
    app._guard()
    page = get_hub().current_page(
        app._sn, run_id=app.run_id, actor=app._actor,
        context_id=app._context_id, page_id=app._page_id,
    )
    if page is None:
        raise ScriptAbort("缺 Chromium 会话", reason_code="channel_missing", status="blocked")
    value = str(selector.get("value") or "")
    try:
        from mino_scout.platform.web.playwright_context import resolve_locator_scope
        from mino_scout.platform.web.playwright_locators import role_pattern
        scope = resolve_locator_scope(page, selector)
        if selector["kind"] == "role":
            params = {"role_name": str(selector.get("name") or "")}
            if selector.get("name_regex"):
                params["role_name_regex"] = selector["name_regex"]
            locator = scope.get_by_role(value, name=role_pattern(params))
        else:
            locator = scope.locator(value) if selector["kind"] == "css" else scope.get_by_test_id(value)
        observation = locator.evaluate_all("""els => {
            const count = els.length;
            if (count > 100) return {count, nodes:[], complete:false};
            return {count, complete:true, nodes:els.map(el => {
            const sensitive = el.type === 'password';
            const style = getComputedStyle(el), rect = el.getBoundingClientRect();
            let ancestorsVisible=true,ancestorsEnabled=true;
            for(let p=el;p;p=p.parentElement || p.getRootNode()?.host) {
                const s=getComputedStyle(p);
                if(p.hidden || p.getAttribute('aria-hidden')==='true' || s.display==='none' || ['hidden','collapse'].includes(s.visibility) || Number(s.opacity)===0) ancestorsVisible=false;
                if(p.inert || p.getAttribute('aria-disabled')==='true') ancestorsEnabled=false;
            }
            return {
                visible: ancestorsVisible && style.visibility !== 'hidden' && style.visibility !== 'collapse' && rect.width > 0 && rect.height > 0,
                enabled: ancestorsEnabled && !el.matches(':disabled') && !el.closest('[aria-disabled="true"], [inert]'),
                focused: el.ownerDocument.activeElement === el,
                ...(['true','false'].includes(el.getAttribute('aria-selected')) ? {selected:el.getAttribute('aria-selected') === 'true'} : {}),
                ...(el.type === 'checkbox' || el.type === 'radio' ? {checked:!!el.checked,checked_known:true}
                    : ['true','false'].includes(el.getAttribute('aria-checked')) ? {checked:el.getAttribute('aria-checked') === 'true',checked_known:true} : {}),
                sensitive, text:sensitive ? '' : (el.innerText || el.textContent || ''),
                class_name: typeof el.className === 'string' ? el.className : '',
                placeholder: el.getAttribute('placeholder') || '',
                client_height: el.clientHeight, scroll_height: el.scrollHeight,
                rendered_lines: Number.parseFloat(style.lineHeight) > 0 ? rect.height / Number.parseFloat(style.lineHeight) : null,
                line_clamp: style.webkitLineClamp || '', overflow: style.overflow,
                text_overflow: el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth,
                ...(sensitive ? {} : 'value' in el ? {value:el.value} : el.isContentEditable ? {value:el.innerText || el.textContent || ''} : {})
            };
            })};
        }""")
        app._guard()
        app._observation_id, app._artifact_id = "obs_" + uuid.uuid4().hex, ""
        result = ActionResult(ok=True, status="pass", summary="已读取控件属性", data=observation)
        app._report("control_observe", result, "playwright", 0, extra={"observation_id": app._observation_id})
        return result.data
    except ScriptAbort:
        raise
    except Exception:
        raise ScriptAbort("控件属性读取失败", reason_code="observation_insufficient", status="blocked") from None


def locator_params(kind: str, value: str, name: str, label: str) -> dict:
    params: dict[str, Any] = {"point_policy": "node", "target": {"text": label}, "selector_text": label}
    if kind == "css":
        params["css"] = value
    elif kind == "test_id":
        params["test_id"] = value
    elif kind == "role":
        params["role"] = value
        params["role_name"] = name or label
        params["selector_text"] = name or label
        params["target"] = {"text": name or label}
    return params


def prepare_input(element, text):
    from mino_scout.runtime.script_contract import ScriptAbort
    info = element.evaluate("""e => ({tag:e.tagName.toLowerCase(),readonly:!!e.readOnly,
        editable:e.isContentEditable,type:e.type || '',
        options:e.tagName==='SELECT' ? Array.from(e.options).map(o=>({label:o.label,value:o.value,disabled:o.disabled || o.parentElement?.disabled===true})):[]})""")
    if info["readonly"]:
        raise ScriptAbort("控件只读", reason_code="preflight_failed", status="blocked")
    if info["tag"] == "select":
        options = info["options"]
        matched = [i for i,o in enumerate(options) if o["label"] == text]
        if not matched:
            matched = [i for i,o in enumerate(options) if o["value"] == text]
        if len(matched) != 1 or options[matched[0]]["disabled"]:
            raise ScriptAbort("选项缺失、不唯一或不可用", reason_code="locator_ambiguous", status="blocked")
        return {"index": matched[0]}
    if info["tag"] not in {"input", "textarea"} and not info["editable"]:
        raise ScriptAbort("目标不是可编辑控件", reason_code="preflight_failed", status="blocked")
    if info["type"] in {"checkbox", "radio", "button", "submit", "file", "hidden", "range", "color"}:
        raise ScriptAbort("该控件不支持文字填入", reason_code="preflight_failed", status="blocked")
    return None


def apply_input(element, text, selection, *, press_enter=False):
    if selection is not None:
        element.select_option(**selection, timeout=5000)
    else:
        element.fill(text, timeout=5000)
        if press_enter:
            element.press("Enter", timeout=5000)


def act(case, kind: str, params: dict, text: str = ""):
    from mino_scout.platform.web.playwright_hub import get_hub
    from mino_scout.platform.web.playwright_locators import (
        dispose_handle,
        locator_from_params,
        resolve_node_element,
    )
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort

    case._guard()
    case._require_channel()
    page = get_hub().current_page(
        case._sn, run_id=case.run_id, actor=case._actor,
        context_id=case._context_id, page_id=case._page_id,
    )
    if page is None:
        raise ScriptAbort("缺 chromium", reason_code="channel_missing")
    if kind not in {"tap", "input", "scroll"}:
        raise ScriptAbort("不支持的 Web 操作", reason_code="locator_invalid", status="blocked")
    capability = {"tap":"tap_element", "input":"input_text", "scroll":"swipe_direction"}[kind]
    case._begin_action(capability, {**params, **({"text": text} if kind != "tap" else {})})
    import time
    started = time.perf_counter()
    reported = False
    writing_started = False

    def report(result):
        nonlocal reported
        reported = True
        case._report(capability, result, "playwright", int((time.perf_counter()-started)*1000))

    try:
        if kind == "scroll":
            dx, dy = params.get("delta_x", 0), params.get("delta_y", 0)
            if any(type(v) is not int or abs(v)>100000 for v in (dx,dy)):
                raise ScriptAbort("无效滚动距离", reason_code="locator_invalid", status="blocked")
            element, handle, err = resolve_node_element(page, params)
            try:
                if element is None:
                    raise ScriptAbort("滚动节点已失效", reason_code="observation_stale", status="blocked")
                before=element.evaluate("""e => ({top:e.scrollTop,left:e.scrollLeft,
                    scrollable:(e.scrollHeight>e.clientHeight+1 && ['auto','scroll'].includes(getComputedStyle(e).overflowY)) ||
                    (e.scrollWidth>e.clientWidth+1 && ['auto','scroll'].includes(getComputedStyle(e).overflowX))})""")
                if not before["scrollable"] or not element.is_visible():
                    raise ScriptAbort("目标不是可见滚动容器", reason_code="preflight_failed", status="blocked")
                case._guard_write_connection()
                writing_started = True
                case.touched=True
                after=element.evaluate("""async (e,p) => {
                    e.scrollBy({top:p.dy,left:p.dx,behavior:'instant'});
                    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
                    return {top:e.scrollTop,left:e.scrollLeft};
                }""", {"dx":dx,"dy":dy})
                action=ActionResult(ok=True,status="pass",summary="已滚动观察节点",data={
                    "before":{"top":before["top"],"left":before["left"]},"after":after,
                    "moved":after["top"]!=before["top"] or after["left"]!=before["left"],
                    "execution":{"execution_started":"yes","phase":"completed","source":"playwright.native.v1"}})
                report(action)
                return action
            finally:
                dispose_handle(handle)
        if params.get("coordinate_space") == "viewport_pixels":
            x, y = params["x"], params["y"]
            viewport = page.viewport_size or {}
            if not (0 <= x < viewport.get("width", 0) and 0 <= y < viewport.get("height", 0)):
                raise ScriptAbort("OCR 坐标超出当前视口", reason_code="observation_stale", status="blocked")
            case._guard_write_connection()
            writing_started = True
            case.touched = True
            page.mouse.click(x, y)
            if kind != "tap":
                page.keyboard.press("ControlOrMeta+A")
                page.keyboard.insert_text(text)
            action = ActionResult(ok=True, summary="已点击 OCR 目标" if kind == "tap" else f"输入 {len(text)} 字", status="pass", data={
                "execution": {"execution_started": "yes", "phase": "completed", "source": "playwright.native.v1"}})
            report(action)
            return action
        if params.get("node_ref"):
            element, handle, err = resolve_node_element(page, params)
            try:
                if element is None:
                    action = ActionResult(ok=False, summary=f"观察节点不可用: {err}", status="fail", data={
                        "execution": {"execution_started": "no", "phase": "preflight",
                                      "reason_code": err or "stale_node_ref"}})
                    report(action)
                    raise ScriptAbort(f"观察节点不可用: {err}", reason_code="locator_missing")
                try:
                    if not element.is_visible() or not element.is_enabled():
                        raise ValueError("stale_node_ref")
                    if kind == "tap":
                        element.click(trial=True, timeout=2000)
                except Exception as exc:
                    action = ActionResult(ok=False, summary="观察节点预检失败", status="fail", data={
                        "execution": {"execution_started": "no", "phase": "preflight",
                                      "reason_code": "stale_node_ref"}})
                    report(action)
                    raise ScriptAbort(f"观察节点预检失败: {type(exc).__name__}", reason_code="preflight_failed") from exc
                selection = prepare_input(element, text) if kind == "input" else None
                case._guard_write_connection()
                writing_started = True
                case.touched = True
                if kind == "tap":
                    element.click(timeout=4000)
                    summary = "已点击观察节点"
                else:
                    apply_input(element, text, selection, press_enter=bool(params.get("press_enter")))
                    summary = f"输入 {len(text)} 字"
                action = ActionResult(ok=True, summary=summary, status="pass", data={
                    "execution": {"execution_started": "yes", "phase": "completed", "source": "playwright.native.v1"}})
            finally:
                dispose_handle(handle)
            report(action)
            return action
        loc = locator_from_params(page, params, name=str(params.get("selector_text") or ""))
        if loc is None:
            action = ActionResult(ok=False, summary="没有点到控件", status="fail", data={
                "execution": {"execution_started": "no", "phase": "preflight", "reason_code": "locator_missing"}})
            report(action)
            raise ScriptAbort("没有点到控件", reason_code="locator_missing")
        try:
            loc.wait_for(state="visible", timeout=5000)
            if not loc.is_enabled():
                raise ValueError("not_enabled")
            if kind == "tap":
                loc.click(trial=True, timeout=5000)
        except Exception as exc:
            action = ActionResult(ok=False, summary="控件预检失败", status="fail", data={
                "execution": {"execution_started": "no", "phase": "preflight", "reason_code": "preflight_failed"}})
            report(action)
            raise ScriptAbort(f"控件预检失败: {type(exc).__name__}", reason_code="preflight_failed") from exc
        selection = prepare_input(loc, text) if kind == "input" else None
        case._guard_write_connection()
        writing_started = True
        case.touched = True
        if kind == "tap":
            loc.click(timeout=5000)
            summary = "已点击"
        else:
            apply_input(loc, text, selection, press_enter=bool(params.get("press_enter")))
            summary = f"输入 {len(text)} 字"
        action = ActionResult(ok=True, summary=summary, status="pass", data={
            "execution": {"execution_started": "yes", "phase": "completed", "source": "playwright.native.v1"}})
    except ScriptAbort as exc:
        if not reported:
            action = ActionResult(ok=False, summary=str(exc), status="blocked", data={
                "execution": {"execution_started": "unknown" if writing_started else "no",
                              "phase": "executor" if writing_started else "preflight", "reason_code": exc.reason_code}})
            report(action)
        raise
    except Exception as exc:
        if not writing_started:
            action = ActionResult(ok=False, summary="页面动作预检失败", status="blocked", data={
                "execution": {"execution_started":"no", "phase":"preflight", "reason_code":"preflight_failed"}})
            report(action)
            raise ScriptAbort("页面动作预检失败", reason_code="preflight_failed", status="blocked") from exc
        action = ActionResult(ok=False, summary="页面动作失败", status="blocked", data={
            "execution": {"execution_started": "unknown", "phase": "executor", "reason_code": "write_outcome_unknown"},
            "execution_control": {"stop_run": True, "reason_code": "write_outcome_unknown",
                                  "resource_isolated": True, "stop_confirmed": False}})
        report(action)
        error = ScriptAbort(f"{type(exc).__name__}", reason_code="write_outcome_unknown", status="blocked",
                            details={"resource_isolated": True, "execution_started": "unknown"})
        case.case._latched_error = case.case._latched_error or error
        raise error from exc
    report(action)
    return action
