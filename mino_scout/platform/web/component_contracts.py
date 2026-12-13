"""Explicit component contracts on the leased page; no framework inference."""
from __future__ import annotations

import base64
from datetime import date
import hashlib
import io
import math
import re
import time
from typing import Any

from mino_scout.platform.web.native_components import _MEDIA, _Operation, _locator, _remove_listener
from mino_scout.runtime.script_contract import ScriptHalt


def _invalid(message: str) -> None:
    from mino_scout.runtime.script_contract import ScriptAbort
    raise ScriptAbort(message, reason_code="data_binding_invalid", status="blocked")


def _same_value(actual: Any, expected: Any) -> bool:
    if type(actual) in {int, float} and type(expected) in {int, float}:
        return (type(actual) is int or math.isfinite(actual)) and (type(expected) is int or math.isfinite(expected)) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(_same_value(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(_same_value(a, e) for a, e in zip(actual, expected))
    return actual == expected


def _expect(actual: Any, expected: Any, reason: str) -> None:
    from mino_scout.runtime.script_contract import ScriptAbort
    if not _same_value(actual, expected):
        raise ScriptAbort("组件回读不符合契约", reason_code=reason, status="blocked")


def _value(loc: Any, attribute: str) -> str | None:
    if attribute:
        return loc.get_attribute(attribute)
    return loc.evaluate("e => 'value' in e ? e.value : e.innerText")


def select_component(app: Any, *, trigger_css: str, popup_css: str, option_css: str,
                     value_css: str, expected_value: str, value_attribute: str = "",
                     frame: Any = None, timeout_ms: int = 10000) -> Any:
    if not isinstance(expected_value, str) or not isinstance(value_attribute, str):
        _invalid("选择组件需要明确的回读契约")
    op = _Operation(app, "tap_element", {"trigger_css": trigger_css, "popup_css": popup_css,
                    "expected_sha256": hashlib.sha256(expected_value.encode()).hexdigest()}, timeout_ms)
    try:
        trigger = _locator(op, trigger_css, frame)
        trigger.click(trial=True, timeout=op.remaining_ms())
        op.write()
        trigger.click(timeout=op.remaining_ms())
        popup = _locator(op, popup_css, frame)
        popup.wait_for(state="visible", timeout=op.remaining_ms())
        option = popup.locator(option_css)
        _expect(option.count(), 1, "locator_ambiguous")
        option.click(trial=True, timeout=op.remaining_ms())
        op.write()
        option.click(timeout=op.remaining_ms())
        while True:
            op.guard()
            actual = _value(_locator(op, value_css, frame), value_attribute)
            if actual == expected_value:
                return op.finish({"value_matches": True, "value_sha256": hashlib.sha256(actual.encode()).hexdigest(),
                                  "association": "explicit_popup_css"}, "组件选择已回读确认")
            op.page.wait_for_timeout(25)
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def expand_tree(app: Any, *, css: str, expanded: bool, toggle_css: str = "",
                frame: Any = None, timeout_ms: int = 10000) -> Any:
    if type(expanded) is not bool:
        _invalid("树节点展开状态必须为 bool")
    op = _Operation(app, "tap_element", {"css": css, "expanded": expanded}, timeout_ms)
    try:
        node = _locator(op, css, frame)
        before = node.get_attribute("aria-expanded")
        if before not in {"true", "false"}:
            _invalid("树节点必须暴露 aria-expanded")
        target = "true" if expanded else "false"
        if before != target:
            toggle = node.locator(toggle_css) if toggle_css else node
            _expect(toggle.count(), 1, "locator_ambiguous")
            toggle.click(trial=True, timeout=op.remaining_ms())
            op.write()
            toggle.click(timeout=op.remaining_ms())
        while True:
            op.guard()
            if _locator(op, css, frame).get_attribute("aria-expanded") == target:
                return op.finish({"expanded": expanded, "changed": before != target,
                                  "children_complete": False}, "树节点展开状态已确认")
            op.page.wait_for_timeout(25)
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def fill_date(app: Any, *, css: str, value: str, frame: Any = None, timeout_ms: int = 10000) -> Any:
    try:
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            _invalid("日期必须是 YYYY-MM-DD")
    except ValueError:
        _invalid("日期必须是有效 YYYY-MM-DD")
    op = _Operation(app, "input_text", {"css": css, "value": value}, timeout_ms)
    try:
        loc = _locator(op, css, frame)
        info = loc.evaluate("e=>({type:e.type,min:e.min,max:e.max,readonly:e.readOnly,disabled:e.disabled})")
        if info["type"] != "date" or info["readonly"] or info["disabled"]:
            _invalid("目标不是可编辑的原生 date input")
        if info["min"] and value < info["min"] or info["max"] and value > info["max"]:
            _invalid("日期超出 min/max")
        loc.click(trial=True, timeout=op.remaining_ms())
        op.write()
        loc.fill(value, timeout=op.remaining_ms())
        _expect(loc.input_value(), value, "date_value_mismatch")
        _expect(loc.evaluate("e=>e.validity.valid"), True, "date_invalid")
        return op.finish({"value_matches": True, "date": value}, "日期值与有效性已回读确认")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def capture_component(app: Any, *, css: str, baseline_path: str = "", frame: Any = None,
                      timeout_ms: int = 10000) -> Any:
    from PIL import Image, ImageChops
    from mino_scout.schemas import CapturedScreen
    if not isinstance(baseline_path, str):
        _invalid("基准路径必须为字符串")
    op = _Operation(app, "screenshot", {"css": css, "baseline_supplied": bool(baseline_path)}, timeout_ms)
    shot = None
    handle = None
    try:
        handle = _locator(op, css, frame).element_handle(timeout=op.remaining_ms())
        loc = handle
        bounds = loc.bounding_box()
        if not bounds or bounds["width"] * bounds["height"] * op.page.evaluate("devicePixelRatio ** 2") > 4000000:
            _invalid("组件截图为空或超过 400 万像素")
        media_before = loc.evaluate(_MEDIA) if loc.evaluate("e=>e.tagName.toLowerCase()") == "video" else None
        if media_before and (not media_before["paused"] or media_before["seeking"] or media_before["ready_state"] < 2):
            _invalid("视频帧取证前必须暂停并完成 seek/解码")
        op.guard()
        raw = loc.screenshot(type="png", timeout=op.remaining_ms(), animations="allow")
        if len(raw) > 20 * 1024 * 1024:
            _invalid("组件截图超过 20 MiB")
        with Image.open(io.BytesIO(raw)) as captured:
            if captured.format != "PNG" or not 0 < captured.width * captured.height <= 4000000:
                _invalid("组件截图格式或像素数量无效")
            image = captured.convert("RGBA")
        shot = CapturedScreen(source="playwright", width=image.width, height=image.height,
                              ok=True, image_mime="image/png", image_base64=base64.b64encode(raw).decode())
        _expect(loc.evaluate("e=>e.isConnected"), True, "component_detached")
        media_after = loc.evaluate(_MEDIA) if media_before else None
        if media_before:
            _expect(media_after["paused"] and not media_after["seeking"] and
                    media_after["current_time"] == media_before["current_time"], True, "media_frame_changed")
        baseline_hash = None
        matched = None
        if baseline_path:
            from pathlib import Path
            if not isinstance(baseline_path, str):
                _invalid("基准必须是明确的本地 PNG 路径")
            import os
            import stat
            path = Path(baseline_path)
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    _invalid("基准必须是普通 PNG 文件")
                baseline = stream.read(20 * 1024 * 1024 + 1)
            if len(baseline) > 20 * 1024 * 1024:
                _invalid("基准超过 20 MiB")
            reference = Image.open(io.BytesIO(baseline))
            if reference.width * reference.height > 4000000:
                _invalid("基准超过 400 万像素")
            if reference.format != "PNG":
                _invalid("基准必须是 PNG")
            reference = reference.convert("RGBA")
            matched = reference.size == image.size
            if matched:
                matched = not any(high for _, high in ImageChops.difference(reference, image).getextrema())
            baseline_hash = hashlib.sha256(baseline).hexdigest()
        if matched is False:
            from mino_scout.runtime.script_contract import ScriptAbort
            raise ScriptAbort("组件像素不符合基准", reason_code="visual_mismatch", status="blocked",
                              details={"image_sha256": hashlib.sha256(raw).hexdigest(), "baseline_sha256": baseline_hash})
        result = op.finish({"image_sha256": hashlib.sha256(raw).hexdigest(), "width": image.width,
                            "height": image.height, "baseline_sha256": baseline_hash,
                            "visual_matches": matched, "comparison": "exact_rgba" if baseline_path else None,
                            "content_verified": matched is True, "media_state": media_after}, "已捕获组件像素证据", image=shot)
        return result
    except (Exception, ScriptHalt) as exc:
        op.fail(exc, image=shot)
    finally:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass


def observe_canvas(app: Any, *, css: str, objects_attribute: str, expected_objects: list[dict[str, Any]],
                   frame: Any = None) -> Any:
    import json
    if not isinstance(objects_attribute, str) or not re.fullmatch(r"data-[a-z0-9-]+", objects_attribute):
        _invalid("Canvas 语义需要显式 data-* 属性契约")
    if not isinstance(expected_objects, list) or len(expected_objects) > 1000:
        _invalid("Canvas 预期对象必须是有界列表")
    if any(not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"] for o in expected_objects):
        _invalid("Canvas 对象必须有稳定 id")
    if len({o["id"] for o in expected_objects}) != len(expected_objects):
        _invalid("Canvas 预期对象 ID 重复")
    try:
        expected_json = json.dumps(expected_objects, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        _invalid("Canvas 预期对象必须是有效 JSON")
    if len(expected_json) > 200000:
        _invalid("Canvas 预期对象契约过大")
    op = _Operation(app, "hierarchy", {"css": css, "objects_attribute": objects_attribute}, 10000)
    try:
        loc = _locator(op, css, frame)
        _expect(loc.evaluate("e=>e.tagName.toLowerCase()"), "canvas", "not_canvas")
        payload = loc.get_attribute(objects_attribute)
        if payload is None or len(payload) > 200000:
            _invalid("Canvas 语义契约缺失或过大")
        actual = json.loads(payload)
        if not isinstance(actual, list) or len(actual) > 1000 or any(not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"] for o in actual):
            _invalid("Canvas 语义不是对象列表")
        _expect(len({o["id"] for o in actual}), len(actual), "canvas_duplicate_id")
        _expect(sorted(actual, key=lambda o:o["id"]), sorted(expected_objects, key=lambda o:o["id"]), "canvas_objects_mismatch")
        return op.finish({"object_count": len(actual), "objects_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                          "objects_match": True, "evidence_source": "application_data_contract",
                          "pixels_verified": False}, "Canvas 对象语义契约已确认")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def observe_pdf(app: Any, *, pdf_ref: str, expected_pages: dict[int, str], frame: Any = None,
                timeout_ms: int = 30000) -> Any:
    """Read explicitly exposed PDF.js document pages, never browser plugin DOM."""
    from mino_scout.platform.web.playwright_context import resolve_frame
    from mino_scout.runtime.script_contract import _frame_chain
    if not isinstance(pdf_ref, str) or not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", pdf_ref):
        _invalid("PDF 需要显式 PDF.js document 引用")
    if any(k in {"constructor", "prototype", "__proto__"} for k in pdf_ref.split('.')):
        _invalid("PDF 引用不安全")
    if not isinstance(expected_pages, dict) or not 1 <= len(expected_pages) <= 50 or any(
        type(k) is not int or k < 1 or not isinstance(v, str) for k, v in expected_pages.items()) or sum(map(len, expected_pages.values())) > 200000:
        _invalid("PDF 需要 1..50 个明确页码与有界预期文本")
    op = _Operation(app, "hierarchy", {"pdf_ref": pdf_ref, "pages": sorted(expected_pages)}, timeout_ms)
    handle = None
    try:
        document = resolve_frame(op.page, _frame_chain(frame)) if frame else op.page
        if document is None:
            _invalid("PDF frame 不存在")
        handle = document.evaluate_handle("ref=>ref.split('.').reduce((v,k)=>v?.[k],window)", pdf_ref)
        count = handle.evaluate("d=>{if(!d || typeof d.getPage!=='function') throw Error('pdf_adapter_unavailable');return d.numPages;}")
        fingerprints = handle.evaluate("d=>Array.from(d.fingerprints || []).slice(0,2)")
        if any(v is not None and (not isinstance(v, str) or len(v) > 128) for v in fingerprints):
            _invalid("PDF 指纹不符合契约")
        if type(count) is not int or max(expected_pages) > count:
            _invalid("PDF 页码越界或文档未就绪")
        evidence = []
        for number, expected in sorted(expected_pages.items()):
            op.guard()
            value = handle.evaluate("""async (d,p)=>{
                let timer;
                try {return await Promise.race([(async()=>{
                    const page=await d.getPage(p.number), content=await page.getTextContent();
                    let text='';
                    for(const item of content.items) {
                        if(typeof item.str!=='string') continue;
                        text+=item.str+(item.hasEOL?'\\n':'');
                        if(text.length>200000) throw Error('pdf_text_limit');
                    }
                    return text;
                })(),new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('pdf_timeout')),p.timeout);})]);}
                finally {clearTimeout(timer);}
            }""", {"number": number, "timeout": max(1, int((op.deadline - time.monotonic()) * 1000))})
            _expect(document.evaluate("([ref,d])=>ref.split('.').reduce((v,k)=>v?.[k],window)===d", [pdf_ref, handle]), True, "pdf_document_changed")
            _expect(value, expected, "pdf_text_mismatch")
            evidence.append({"page": number, "text_sha256": hashlib.sha256(value.encode()).hexdigest(), "length": len(value)})
        return op.finish({"num_pages": count, "document_fingerprints": fingerprints, "verified_pages": evidence,
                          "all_pages_verified": len(evidence) == count, "render_verified": False,
                          "text_join": "item.str_plus_hasEOL_newline"}, "PDF 指定页文本已确认")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)
    finally:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass


def choose_files(app: Any, *, css: str, paths: list[str], frame: Any = None,
                 timeout_ms: int = 10000) -> Any:
    """Capture a browser filechooser and set its input through Playwright."""
    from pathlib import Path
    import os
    import stat
    import mimetypes
    if not isinstance(paths, list) or not 1 <= len(paths) <= 20 or any(not isinstance(p, str) or not p for p in paths):
        _invalid("选择文件需要 1..20 个普通文件")
    app.case._require_web_capability("file_upload")
    op = _Operation(app, "upload_file", {"css": css, "file_count": len(paths)}, timeout_ms)
    try:
        payload, metadata, total = [], [], 0
        for path in paths:
            op.guard()
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    _invalid("文件选择只接受普通文件")
                data = stream.read(20 * 1024 * 1024 - total + 1)
            total += len(data)
            if total > 20 * 1024 * 1024:
                _invalid("选择文件总量超过 20 MiB")
            payload.append({"name": Path(path).name, "mimeType": mimetypes.guess_type(Path(path).name)[0] or "application/octet-stream", "buffer": data})
            metadata.append({"name": Path(path).name, "size": len(data)})
        loc = _locator(op, css, frame)
        loc.click(trial=True, timeout=op.remaining_ms())
        op.write()
        with op.page.expect_file_chooser(timeout=op.remaining_ms()) as event:
            loc.click(timeout=op.remaining_ms())
        chooser = event.value
        if len(paths) > 1 and not chooser.is_multiple():
            _invalid("文件选择器不支持多选")
        op.write()
        chooser.set_files(payload, timeout=op.remaining_ms())
        selected = chooser.element.evaluate("e=>Array.from(e.files || [],f=>({name:f.name,size:f.size}))")
        _expect(selected, metadata, "filechooser_value_mismatch")
        return op.finish({"files": selected, "selection_verified": True, "upload_verified": False,
                          "delivery": "browser_filechooser_set_files", "os_dialog_verified": False}, "浏览器文件选择结果已回读")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def save_editor(app: Any, *, save_css: str, response_url: str, request_json: dict[str, Any],
                expected_response: dict[str, Any], scope_css: str, adapter: str, expected_text: str,
                editor_ref: str = "", frame: Any = None, timeout_ms: int = 30000, request_method: str = "POST") -> Any:
    """Bind save to an exact write request/JSON receipt and reload model readback."""
    import json
    from mino_scout.platform.web.editor_adapter import _READ, _RESOLVE
    from mino_scout.platform.web.playwright_context import resolve_locator_scope
    from mino_scout.runtime.script_contract import _frame_chain
    from playwright.sync_api import Error as PlaywrightError
    from mino_scout.runtime.secret_redaction import remember
    if request_method not in {"POST", "PUT", "PATCH"}:
        _invalid("保存请求方法必须为 POST/PUT/PATCH")
    if adapter not in {"contenteditable", "codemirror5", "codemirror6", "monaco", "prosemirror"}:
        _invalid("保存需要支持的编辑器适配器")
    if not isinstance(response_url, str) or not response_url.startswith(("https://", "http://")):
        _invalid("保存需要精确 HTTP 响应 URL")
    if not isinstance(request_json, dict) or not isinstance(expected_response, dict) or not isinstance(expected_text, str) or len(expected_text) > 100000:
        _invalid("保存需要明确请求、回执及文本契约")
    if adapter in {"codemirror6", "prosemirror"} and (not isinstance(editor_ref, str) or
        not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", editor_ref) or
        any(k in {"constructor", "prototype", "__proto__"} for k in editor_ref.split('.'))):
        _invalid("保存需要明确安全的 editor_ref")
    try:
        serialized = json.dumps(request_json, sort_keys=True, ensure_ascii=False, allow_nan=False)
        receipt = json.dumps(expected_response, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        _invalid("保存契约必须是有效的 JSON 对象")
    if len(serialized) + len(receipt) > 200000:
        _invalid("保存请求或回执契约过大")
    remember(expected_text)
    for value in (serialized, receipt):
        remember(value)
    op = _Operation(app, "tap_element", {"save_css": save_css,
        "request_sha256": hashlib.sha256(serialized.encode()).hexdigest()}, timeout_ms)
    handle = None
    requests: list[Any] = []
    attached = False
    def matches_request(request: Any) -> bool:
        if request.url != response_url or request.method != request_method:
            return False
        try:
            return _same_value(request.post_data_json, request_json)
        except Exception:
            return False
    def on_request(request: Any) -> None:
        if matches_request(request) and len(requests) < 3:
            requests.append(request)
    try:
        root = _locator(op, scope_css, frame)
        handle = root.evaluate_handle(_RESOLVE, {"kind": adapter, "ref": editor_ref})
        current = handle.evaluate(_READ)["value"]
        handle.dispose()
        handle = None
        _expect(current.replace('\r\n', '\n'), expected_text.replace('\r\n', '\n'), "save_editor_value_mismatch")
        loc = _locator(op, save_css, frame)
        loc.click(trial=True, timeout=op.remaining_ms())
        op.page.on("request", on_request)
        attached = True
        op.write()
        with op.page.expect_event("requestfinished", predicate=lambda r: r in requests, timeout=op.remaining_ms()) as completed:
            with op.page.expect_response(lambda r: r.request in requests, timeout=op.remaining_ms()) as event:
                loc.click(timeout=op.remaining_ms())
        quiet_until = min(op.deadline, time.monotonic() + .1)
        while time.monotonic() < quiet_until:
            op.guard()
            op.page.wait_for_timeout(20)
        _expect(len(requests), 1, "save_request_ambiguous")
        response = event.value
        _expect(completed.value is response.request, True, "save_request_identity_mismatch")
        if not 200 <= response.status < 300:
            _expect(response.status, 200, "save_response_status")
        op.guard()
        # JSON parsing follows body arrival; only bounded application receipts are accepted.
        body = response.body()
        if len(body) > 200000:
            _invalid("保存回执过大")
        _expect(json.loads(body), expected_response, "save_receipt_mismatch")
        op.write()
        op.page.reload(wait_until="domcontentloaded", timeout=max(1, int((op.deadline-time.monotonic())*1000)))
        while True:
            op.guard()
            scope = resolve_locator_scope(op.page, {"frame_path": _frame_chain(frame)})
            root = scope.locator(scope_css)
            root.wait_for(state="visible", timeout=op.remaining_ms())
            _expect(root.count(), 1, "locator_ambiguous")
            try:
                handle = root.evaluate_handle(_RESOLVE, {"kind": adapter, "ref": editor_ref})
            except PlaywrightError as exc:
                if "adapter_unavailable" not in str(exc) and "editor_model_missing" not in str(exc):
                    raise
                op.page.wait_for_timeout(25)
                continue
            try:
                value = handle.evaluate(_READ)["value"]
            finally:
                handle.dispose()
                handle = None
            if value.replace('\r\n', '\n') == expected_text.replace('\r\n', '\n'):
                _expect(len(requests), 1, "save_request_ambiguous")
                _remove_listener(op.page, "request", on_request, strict=True, operation=op)
                attached = False
                return op.finish({"saved_verified": True, "verification": "write_receipt_and_reload_model", "request_method": request_method,
                    "response_status": response.status, "response_sha256": hashlib.sha256(body).hexdigest(),
                    "value_sha256": hashlib.sha256(value.encode()).hexdigest(), "adapter": adapter}, "保存回执与刷新后的模型内容已确认")
            op.page.wait_for_timeout(25)
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)
    finally:
        if attached:
            _remove_listener(op.page, "request", on_request, operation=op)
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass
