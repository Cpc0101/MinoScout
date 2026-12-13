"""Playwright 定位：文案 / CSS / data-testid，与 Nexus params 对齐。"""
from __future__ import annotations

import re
from typing import Any

from mino_scout.platform.web.playwright_context import resolve_locator_scope

# 定价页等站点会在可见文案里插入零宽字符，exact 字符串因此 0 命中。
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_INVISIBLE_GAP = r"[\u200b-\u200f\u2060\ufeff]*"


def normalize_visible_text(value: str) -> str:
    return _INVISIBLE.sub("", str(value or "")).strip()


def exact_visible_pattern(label: str) -> re.Pattern[str] | None:
    """可见文案的精确匹配。字符之间允许零宽字符，不把子串当成命中。"""
    text = normalize_visible_text(label)
    if not text:
        return None
    body = _INVISIBLE_GAP.join(re.escape(ch) for ch in text)
    return re.compile(f"^{_INVISIBLE_GAP}{body}{_INVISIBLE_GAP}$")


def unique_exact_text(scope: Any, label: str) -> tuple[Any | None, int]:
    """只在恰好一个命中时返回 locator。0 与多个都不是可点目标。"""
    pattern = exact_visible_pattern(label)
    if pattern is None or scope is None:
        return None, 0
    try:
        loc = scope.get_by_text(pattern)
        count = int(loc.count())
    except Exception:
        return None, 0
    if count == 1:
        return loc, 1
    return None, count


def _p(params: dict[str, Any] | None) -> dict[str, Any]:
    return dict(params or {})


def css_selector_from_params(params: dict[str, Any] | None) -> str:
    p = _p(params)
    for key in ("css", "selector", "css_selector"):
        val = str(p.get(key) or "").strip()
        if val:
            return val
    tid = str(p.get("test_id") or p.get("data_testid") or p.get("data-testid") or "").strip()
    if tid:
        esc = tid.replace("\\", "\\\\").replace('"', '\\"')
        return f'[data-testid="{esc}"]'
    return ""


_NODE_REF_JS = """p => {
    const state = window.__minoObservation;
    if (!state || state.snapshot !== p.snapshot_id) throw new Error('stale_observation');
    const entry = state.elements.get(p.node_ref);
    if (!entry || !entry.el.isConnected) throw new Error('stale_node_ref');
    if (state.identityOf && JSON.stringify(state.identityOf(entry.el))!==JSON.stringify(entry.identity)) throw new Error('recycled_node_ref');
    return entry.el;
}"""


def resolve_node_element(page: Any, params: dict[str, Any] | None) -> tuple[Any | None, Any | None, str]:
    """按 observation 的 node_ref/snapshot_id 取回元素。返回 (element, handle, error)。"""
    from mino_scout.platform.web.playwright_context import frame_chain_from_params, resolve_frame

    p = _p(params)
    root = page
    chain = frame_chain_from_params(p)
    if chain:
        root = resolve_frame(page, chain)
        if root is None:
            return None, None, "frame_missing"
    handle = None
    try:
        handle = root.evaluate_handle(_NODE_REF_JS, {
            "node_ref": p.get("node_ref"), "snapshot_id": p.get("snapshot_id"),
        })
        element = handle.as_element() if handle is not None else None
    except Exception as exc:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass
        return None, None, f"stale_node_ref:{type(exc).__name__}"
    if element is None:
        try:
            handle.dispose()
        except Exception:
            pass
        return None, None, "stale_node_ref"
    return element, handle, ""


def dispose_handle(handle: Any) -> None:
    if handle is None:
        return
    try:
        handle.dispose()
    except Exception:
        pass


def role_pattern(params):
    regex = params.get("role_name_regex")
    if regex is None:
        return exact_visible_pattern(str(params.get("role_name") or ""))
    from mino_scout.runtime.script_contract import ScriptAbort
    if not isinstance(regex, str) or not regex or len(regex) > 256:
        raise ScriptAbort("role_name_regex 无效", reason_code="locator_invalid", status="blocked")
    try:
        return re.compile(regex)
    except re.error as exc:
        raise ScriptAbort("role_name_regex 无效", reason_code="locator_invalid", status="blocked") from exc


def locator_from_params(page: Any, params: dict[str, Any] | None, *, name: str = "") -> Any | None:
    """按 css → testid → 文案角色链解析第一个可用 locator。"""
    p = _p(params)
    scope = resolve_locator_scope(page, p)
    css = css_selector_from_params(p)
    if p.get("require_unique") or p.get("role"):
        from mino_scout.runtime.script_contract import ScriptAbort
        if css:
            loc = scope.locator(css)
        elif p.get("role"):
            pattern = role_pattern(p)
            if pattern is None:
                raise ScriptAbort("动态对象缺少明确文案", reason_code="locator_missing", status="blocked")
            loc = scope.get_by_role(str(p["role"]), name=pattern)
        else:
            pattern = exact_visible_pattern(str(p.get("selector_text") or name or ""))
            if pattern is None:
                raise ScriptAbort("动态对象缺少明确文案", reason_code="locator_missing", status="blocked")
            loc = scope.get_by_text(pattern)
        count = int(loc.count())
        if count > 1:
            raise ScriptAbort("动态对象有多个候选", reason_code="locator_ambiguous", status="blocked")
        return loc if count == 1 else None
    if css:
        from mino_scout.runtime.script_contract import ScriptAbort
        loc = scope.locator(css)
        count = int(loc.count())
        if count > 1:
            raise ScriptAbort("定位命中多个控件", reason_code="locator_ambiguous", status="blocked")
        return loc if count == 1 else None
    label = normalize_visible_text(str(name or "") or str(p.get("selector_text") or p.get("text") or ""))
    pattern = exact_visible_pattern(label)
    if pattern is None:
        return None
    locators = (
        scope.get_by_role("button", name=pattern),
        scope.get_by_role("link", name=pattern),
        scope.get_by_role("tab", name=pattern),
        scope.get_by_role("menuitem", name=pattern),
        scope.get_by_role("textbox", name=pattern),
        scope.get_by_placeholder(pattern),
        scope.get_by_label(pattern),
        scope.get_by_text(pattern),
    )
    for loc in locators:
        try:
            if int(loc.count()) == 1:
                return loc
        except Exception:
            continue
    return None


def click_locator(loc: Any, *, timeout_ms: int = 4000) -> None:
    loc.click(timeout=timeout_ms)


def input_locators_for_field(
    page: Any,
    login_field: str,
    name: str,
    text: str,
    params: dict[str, Any] | None = None,
) -> list[Any]:
    scope = resolve_locator_scope(page, params)
    candidates: list[Any] = []
    lf = str(login_field or "").strip().lower()
    if lf == "email":
        candidates.extend((
            scope.locator("input[type='email']"),
            scope.locator("input[autocomplete='email']"),
            scope.locator("input[name*='email' i]"),
            scope.get_by_placeholder(re.compile(r"email|邮箱|e-?mail", re.I)),
            scope.get_by_label(re.compile(r"email|邮箱", re.I)),
            scope.get_by_role("textbox", name=re.compile(r"email|邮箱", re.I)),
        ))
    elif lf == "phone":
        candidates.extend((
            scope.locator("input[type='tel']"),
            scope.locator("input[autocomplete='tel']"),
            scope.locator("input[name*='phone' i], input[name*='mobile' i]"),
            scope.get_by_placeholder(re.compile(r"手机|phone|mobile", re.I)),
            scope.get_by_label(re.compile(r"手机|phone", re.I)),
        ))
    elif lf == "sms_code":
        candidates.extend((
            scope.locator("input[autocomplete='one-time-code']"),
            scope.locator("input[name*='otp' i], input[name*='code' i], input[name*='captcha' i]"),
            scope.get_by_placeholder(re.compile(r"验证码|code|otp", re.I)),
            scope.get_by_label(re.compile(r"验证码|code", re.I)),
        ))
    elif lf == "password":
        candidates.extend((
            scope.locator("input[type='password']"),
            scope.get_by_placeholder(re.compile(r"密码|password", re.I)),
        ))
    css = css_selector_from_params({"css": name} if name.startswith(("#", ".", "[")) else {})
    if css:
        candidates.append(scope.locator(css))
    if name and lf not in ("email", "phone", "sms_code", "password"):
        loc = locator_from_params(page, {**(params or {}), "selector_text": name}, name=name)
        if loc is not None:
            candidates.append(loc)
    raw = (text or "").strip()
    if not lf and "@" in raw:
        candidates.extend((
            scope.locator("input[type='email']"),
            scope.locator("input[autocomplete='email']"),
            scope.get_by_placeholder(re.compile(r"email|邮箱", re.I)),
        ))
    if re.fullmatch(r"1\d{10}", raw):
        candidates.extend((
            scope.get_by_placeholder(re.compile(r"手机")),
            scope.locator("input[type='tel']"),
            scope.locator("input[name*='phone' i], input[name*='mobile' i]"),
        ))
    elif re.fullmatch(r"\d{4,8}", raw):
        candidates.extend((
            scope.get_by_placeholder(re.compile(r"验证码")),
            scope.locator("input[autocomplete='one-time-code']"),
        ))
    return candidates
