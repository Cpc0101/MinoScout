"""Playwright 作用域：iframe 链、Shadow host、多 Tab 的 page 解析。"""
from __future__ import annotations

from typing import Any


def frame_chain_from_params(params: dict[str, Any] | None) -> list[str]:
    p = dict(params or {})
    for key in ("frame_path", "frame_selectors", "frame_chain", "iframe_path"):
        raw = p.get(key)
        if isinstance(raw, (list, tuple)):
            chain = [str(x).strip() for x in raw if str(x).strip()]
            if chain:
                return chain
    one = str(
        p.get("frame_selector")
        or p.get("iframe_selector")
        or p.get("iframe")
        or ""
    ).strip()
    return [one] if one else []


def shadow_host_from_params(params: dict[str, Any] | None) -> str:
    p = dict(params or {})
    return str(p.get("shadow_host_css") or p.get("shadow_host") or "").strip()


def resolve_locator_scope(page: Any, params: dict[str, Any] | None) -> Any:
    """返回可作 locator / get_by_role 的根：Page、Frame、FrameLocator 或 Locator。"""
    scope: Any = page
    for sel in frame_chain_from_params(params):
        scope = scope.frame_locator(sel)
    frame_name = str((params or {}).get("frame_name") or "").strip()
    if frame_name and not frame_chain_from_params(params):
        matches = [fr for fr in page.frames if fr.name == frame_name]
        fr = matches[0] if len(matches) == 1 else None
        if fr is None:
            from mino_scout.runtime.script_contract import ScriptAbort
            raise ScriptAbort("frame 名称未找到", reason_code="locator_missing", status="blocked")
        scope = fr
    host = shadow_host_from_params(params)
    if host:
        try:
            loc = scope.locator(host) if hasattr(scope, "locator") else page.locator(host)
            if (params or {}).get("require_unique") and int(loc.count()) == 0:
                from mino_scout.runtime.script_contract import ScriptAbort
                raise ScriptAbort("动态对象作用域未找到", reason_code="locator_missing", status="blocked")
            count = int(loc.count())
            if count != 1:
                from mino_scout.runtime.script_contract import ScriptAbort
                raise ScriptAbort("Shadow host 缺失或不唯一", reason_code="locator_ambiguous" if count else "locator_missing", status="blocked")
            if count > 0:
                if (params or {}).get("require_unique"):
                    if int(loc.count()) != 1:
                        from mino_scout.runtime.script_contract import ScriptAbort
                        raise ScriptAbort("动态对象作用域不唯一", reason_code="locator_ambiguous", status="blocked")
                    scope = loc
                else:
                    scope = loc
        except Exception:
            raise
    container = str((params or {}).get("scope_css") or "").strip()
    if container:
        scope = scope.locator(container)
        if int(scope.count()) != 1:
            from mino_scout.runtime.script_contract import ScriptAbort
            raise ScriptAbort("动态对象作用域不唯一", reason_code="locator_ambiguous", status="blocked")
    related = str((params or {}).get("related_to_css") or "").strip()
    if related:
        from mino_scout.runtime.script_contract import ScriptAbort
        trigger = scope.locator(related)
        if int(trigger.count()) != 1:
            raise ScriptAbort("浮层触发器缺失或不唯一", reason_code="locator_ambiguous", status="blocked")
        relation = str((params or {}).get("relation") or "aria-controls")
        if relation not in {"aria-controls", "aria-owns"}:
            raise ScriptAbort("不支持的浮层关联", reason_code="locator_invalid", status="blocked")
        handle = trigger.evaluate_handle(r"""(e, attr) => {
            const ids=(e.getAttribute(attr)||'').trim().split(/\s+/).filter(Boolean);
            if(ids.length!==1) throw new Error('related_scope_not_unique');
            const target=e.getRootNode().getElementById(ids[0]);
            if(!target) throw new Error('related_scope_missing');
            return target;
        }""", relation)
        try:
            element = handle.as_element()
            if element is None:
                raise ScriptAbort("关联浮层未找到", reason_code="locator_missing", status="blocked")
            # Playwright resolves this selector in the trigger's document.
            selector = element.evaluate("e => '#' + CSS.escape(e.id)")
            document_scope: Any = page
            for sel in frame_chain_from_params(params):
                document_scope = document_scope.frame_locator(sel)
            if frame_name and not frame_chain_from_params(params):
                document_scope = page.frame(name=frame_name)
            target = document_scope.locator(selector)
            if int(target.count()) != 1:
                raise ScriptAbort("关联浮层不唯一", reason_code="locator_ambiguous", status="blocked")
            scope = target
        finally:
            handle.dispose()
    return scope


def resolve_aria_root(page: Any, params: dict[str, Any] | None) -> Any:
    """aria_snapshot / DOM 采集根：默认主 frame 的 body。"""
    scope = resolve_locator_scope(page, params)
    if (params or {}).get("scope_css") or shadow_host_from_params(params) or (params or {}).get("related_to_css"):
        return scope
    if hasattr(scope, "locator"):
        return scope.locator("body")
    return page.locator("body")


# ---- 多级 iframe：Frame ↔ 选择器链 --------------------------------------

_ATTR_ESCAPE = str.maketrans({"\\": "\\\\", '"': '\\"'})


def _attr(name: str, value: str) -> str:
    return f'iframe[{name}="{value.translate(_ATTR_ESCAPE)}"]'


def frame_selector(frame: Any) -> str:
    """给一个 Frame 算出父文档中唯一的 iframe 选择器。

    优先 id/name/title/src 唯一匹配，否则退回同文档 iframe 序号。
    返回空串表示该 frame 已经脱离页面或无法定位。
    """
    try:
        element = frame.frame_element()
    except Exception:
        return ""
    try:
        info = element.evaluate(
            "e => ({tag: e.tagName.toLowerCase(), testid: e.getAttribute('data-testid') || '', id: e.id || '', name: e.getAttribute('name') || '',"
            " title: e.getAttribute('title') || '', src: e.getAttribute('src') || '',"
            " index: Array.from(e.ownerDocument.querySelectorAll('iframe,frame')).indexOf(e)})"
        ) or {}
    except Exception:
        return ""
    parent = getattr(frame, "parent_frame", None)
    candidates: list[str] = []
    for key in ("testid", "id", "name", "title", "src"):
        value = str(info.get(key) or "")
        if value:
            candidates.append(_attr("data-testid" if key == "testid" else key, value).replace("iframe[", str(info.get("tag") or "iframe") + "[", 1))
    for candidate in candidates:
        try:
            count = int(parent.locator(candidate).count()) if parent is not None else 1
        except Exception:
            count = 0
        if count == 1:
            return candidate
    try:
        composed = element.evaluate("""e => {
            function path(node) {
                const parts=[];
                for(let p=node;p && p.nodeType===1;p=p.parentElement) {
                    const tag=p.tagName.toLowerCase();
                    const position=Array.from(p.parentNode.children).filter(n=>n.tagName===p.tagName).indexOf(p)+1;
                    parts.unshift(tag+':nth-of-type('+position+')');
                }
                return parts.join(' > ');
            }
            const parts=[path(e)];
            let root=e.getRootNode();
            while(root.host) {parts.unshift(path(root.host));root=root.host.getRootNode();}
            return parts.join(' >> ');
        }""")
        if composed and parent is not None:
            candidate = parent.locator(composed)
            if int(candidate.count()) == 1:
                handle = candidate.element_handle()
                try:
                    if handle is not None and handle.evaluate("(a,b) => a===b",element):
                        return composed
                finally:
                    if handle is not None:
                        handle.dispose()
    except Exception:
        pass
    index = info.get("index")
    if isinstance(index, int) and index >= 0:
        return f"iframe,frame >> nth={index}"
    return ""


def frame_selectors_of(frame: Any, cache: dict[int, list[str]] | None = None) -> list[str]:
    """从主 frame 到目标 frame 的选择器链。"""
    store = cache if cache is not None else {}
    pending: list[tuple[int, str]] = []
    node = frame
    seen: set[int] = set()
    chain: list[str] = []
    while node is not None:
        key = id(node)
        if key in seen:
            return []
        seen.add(key)
        if key in store:
            chain = list(store[key])
            break
        parent = getattr(node, "parent_frame", None)
        if parent is None:
            store[key] = []
            break
        selector = frame_selector(node)
        if not selector:
            return []
        pending.append((key, selector))
        node = parent
    for key, selector in reversed(pending):
        chain = chain + [selector]
        store[key] = list(chain)
    return list(chain)


def resolve_frame(page: Any, selectors: list[str] | tuple[str, ...]) -> Any | None:
    """按选择器链找到 Playwright Frame；找不到时返回 None。"""
    wanted = [str(s) for s in (selectors or []) if str(s)]
    if not wanted:
        return getattr(page, "main_frame", None)
    scope = getattr(page, "main_frame", None)
    if scope is None:
        return None
    for selector in wanted:
        element = None
        try:
            locator = scope.locator(selector)
            if int(locator.count()) != 1:
                return None
            element = locator.element_handle()
            if element is None:
                return None
            scope = element.content_frame()
            if scope is None:
                return None
        except Exception:
            return None
        finally:
            if element is not None:
                try:
                    element.dispose()
                except Exception:
                    pass
    return scope
