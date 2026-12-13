"""Exact observations and bounded polling; no generated-model fallback."""
from __future__ import annotations

import time


def control_selector(app, control):
    from mino_scout.runtime.script_contract import ScriptAbort
    cell = app._control_cell(control)
    selector = cell.get("selector") or {}
    if not app.case.authoring and (selector.get("name_regex") or cell.get("selectors")):
        raise ScriptAbort("正式执行需要冻结的单一定位，不能探索正则／备用候选",
                          reason_code="locator_exploration_denied", status="blocked")
    selector = {**selector, **{key: cell[key] for key in ("scope_css", "frame_selector", "frame_path", "frame_selectors", "shadow_host_css", "related_to_css", "relation", "require_unique") if key in cell}}
    return selector


def control_nodes(app, control, nodes):
    from mino_scout.runtime.script_contract import ScriptAbort
    selector = control_selector(app, control)
    key = {"text": "text", "resource_id": "resource_id", "content_desc": "content_desc", "class": "class",
           "name": "content_desc", "accessibility_id": "content_desc", "label": "text", "title": "text", "role": "role"}.get(selector.get("kind"))
    value = selector.get("value") or selector.get("name")
    if key is None or not value:
        raise ScriptAbort("该定位尚无可用于确定性断言的节点属性，请使用原生文字/ID定位或显式 OCR 文字断言",
                          reason_code="observation_insufficient", status="blocked")
    found = [n for n in nodes if str(n.get(key) or "") == str(value)]
    if selector.get("kind") == "role" and selector.get("name"):
        found = [n for n in found if selector["name"] in {n.get("text"), n.get("content_desc")}]
    return found


def read_condition(app, kind, subject, control, ocr, region):
    from mino_scout.runtime.script_contract import ScriptAbort
    if ocr:
        if kind != "text" or control:
            raise ScriptAbort("OCR 只验证指定区域的文字，不验证原生控件状态", reason_code="observation_insufficient", status="blocked")
        data = app.ocr(region=region).data
        nodes = data.get("nodes", [])
        matched = [n for n in nodes if n["text"] == subject]
        actual = {"matched": [n["text"] for n in matched], "observed": [n["text"] for n in nodes]}
        return bool(matched), actual, not any(n["confidence"] < .8 for n in nodes)
    data, nodes, complete = {}, [], False
    if control:
        selector = control_selector(app, control)
        if app._platform == "web" and selector.get("kind") in {"css", "test_id", "role"}:
            from mino_scout.platform.web.script import observe_control
            observation = observe_control(app, selector)
            nodes = observation["nodes"]
            complete = True
            if kind in {"texts", "values"}:
                field = "text" if kind == "texts" else "value"
                known = observation.get("complete", True) and all(field in node and node[field] is not None and not node.get("sensitive") for node in nodes)
                return [node.get(field) for node in nodes], {kind: [node.get(field) for node in nodes]}, known
            if kind == "count":
                return observation["count"], {"count": observation["count"]}, True
            if observation["count"] != 1:
                return (False, {"matches": observation["count"]}, observation["count"] == 0) if kind == "state" and subject == "visible" else (None, {"matches": observation["count"]}, False)
    if not data and not (control and app._platform == "web" and selector.get("kind") in {"css", "test_id", "role"}):
        data = app.hierarchy().data
        nodes = data.get("nodes", [])
        complete = not data.get("truncated", True)
        if app._platform == "web":
            complete = complete and data.get("complete") is True
        if control:
            if not data.get("structured"):
                return None, {"reason": "structured_nodes_missing"}, False
            nodes = control_nodes(app, control, nodes)
            if selector.get("require_unique") and kind != "count" and len(nodes) != 1:
                return None, {"matches": len(nodes)}, False
    if kind == "count":
        return len(nodes), {"count": len(nodes)}, complete
    if kind == "state" and subject == "visible":
        visible = any(n.get("visible") is True for n in nodes)
        known = visible or complete and all(type(n.get("visible")) is bool for n in nodes)
        return visible if known else None, {"visible": visible if known else None, "matches": len(nodes)}, known
    if kind in {"state", "value", "content"}:
        if len(nodes) != 1:
            return None, {"matches": len(nodes)}, False
        node = nodes[0]
        if kind in {"value", "content"} and node.get("sensitive"):
            return None, {"reason": "secret_value_unreadable"}, False
        field = subject if kind == "state" else "text" if kind == "content" else "value"
        if field == "value" and "value" not in node and node.get("editable"):
            field = "text"
        known = field in node and node[field] is not None and (field != "checked" or node.get("checked_known", True))
        return node.get(field), {field: node.get(field)}, known and complete
    texts = [str(n.get(k) or "") for n in nodes for k in ("text", "content_desc") if n.get(k)]
    if not nodes and not control:
        texts = str(data.get("text") or "").splitlines()
    if control and not subject:
        visible = [n for n in nodes if n.get("visible") is not False]
        return bool(visible), {"matches": len(nodes)}, complete or bool(visible)
    matched = [s for s in texts if s == subject]
    # Positive exact text can be established in a partial tree; absence cannot.
    return bool(matched), {"matched": matched, "observed": list(dict.fromkeys(texts))[:32]}, complete or bool(matched)


def observe(app, control, field, text):
    """Read a business signal without declaring an expectation or adding an assertion."""
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
    fields = {"visible", "enabled", "checked", "selected", "focused", "value", "text", "count", "text_present",
              "texts", "values", "class_name", "placeholder", "client_height", "scroll_height", "rendered_lines", "line_clamp", "overflow", "text_overflow"}
    if field not in fields or not control and field != "text_present" or field == "text_present" and not text:
        raise ScriptAbort("观察需要控件及明确属性，或 text_present 与精确文字", reason_code="observation_invalid", status="blocked")
    app._guard()
    kind = {"texts": "texts", "values": "values", "value": "value", "text": "content", "count": "count", "text_present": "text"}.get(field, "state")
    subject = text if field == "text_present" else field if kind == "state" else ""
    value, detail, known = read_condition(app, kind, subject, control, False, None)
    signal = ActionResult(ok=True, status="pass", summary="已读取业务信号", data={
        "value": value if known else None, "known": bool(known), "detail": detail,
        "observation_id": app._observation_id, "artifact_id": app._artifact_id,
    })
    app._report('business_observe', signal, 'deterministic', 0, extra={'observation_id': app._observation_id, 'observed_object': {'app_key': app.key, 'control': control, 'field': field, 'text': text}})
    return signal


def _fold_text(value):
    return "".join(ch for ch in str(value).casefold() if not ch.isspace())


def loose_text(expected, observed):
    """Spacing, case and joined words. Not a substring and not a synonym."""
    needle = _fold_text(expected)
    if len(needle) < 2:
        return ""
    for item in observed:
        if _fold_text(item) == needle:
            return str(item)
    return ""


def verify(app, kind, subject, *, control="", wanted=True, timeout_ms=0, ocr=False, region=None, strict=False):
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
    if type(timeout_ms) is not int or not 0 <= timeout_ms <= 60000:
        raise ScriptAbort("timeout_ms 必须是 0..60000", reason_code="assertion_invalid", status="blocked")
    if kind == "state" and (not control or subject not in {"visible", "enabled", "checked", "selected", "focused"}):
        raise ScriptAbort("状态断言需要控件和受支持的状态", reason_code="assertion_invalid", status="blocked")
    if kind == "count" and (not control or type(wanted) is not int or wanted < 0):
        raise ScriptAbort("数量断言需要控件和非负整数", reason_code="assertion_invalid", status="blocked")
    if kind in {"state", "text"} and type(wanted) is not bool or kind == "text" and not subject and not control:
        raise ScriptAbort("文字/状态断言需要明确目标和布尔预期", reason_code="assertion_invalid", status="blocked")
    deadline = time.monotonic() + timeout_ms / 1000
    expected = {"control": control, "text" if kind == "text" else "state": subject, "expected": wanted}
    while True:
        app._guard()
        value, actual, sufficient = read_condition(app, kind, subject, control, ocr, region)
        field = {'value': 'value', 'content': 'text', 'count': 'count', 'text': 'text_present'}.get(kind, subject)
        obs = app.case._observations.get(app._observation_id)
        if obs:
            obs['object'] = {'app_key': app.key, 'control': control, 'field': field, 'text': subject if kind == 'text' else ''}
        passed = sufficient and type(value) is type(wanted) and value == wanted
        if passed or time.monotonic() >= deadline:
            close = ""
            if app.case.authoring and app.case._role != "check" and not strict and not passed and kind == "text" and wanted is True and sufficient and subject:
                close = loose_text(subject, (actual or {}).get("observed") or [])
            if close:
                app.case._assert("ocr_text" if ocr else kind, "accepted", expected=expected, actual={**(actual or {}), "accepted_text": close, "strict": bool(strict)},
                                 observation_id=app._observation_id, artifact_id=app._artifact_id, app=app.key,
                                 reason_code="accepted_difference", message=f"候选文案匹配，未核验：期望「{subject}」，实际「{close}」")
                app.case._accepted_differences.append({"expected": str(subject), "actual": close, "source_ref": app.case._source_ref, "artifact_id": app._artifact_id or ""})
                return ActionResult(ok=True, status="accepted", summary=f"候选文案匹配，尚未验证：{close}", data={**(actual or {}), "accepted_text": close, "business_verified": False})
            status = "pass" if passed else "fail" if sufficient else "unknown"
            reason = "" if passed else "assertion_failed" if sufficient else "observation_insufficient"
            app.case._assert("ocr_text" if ocr else kind, status, expected=expected, actual=actual,
                             observation_id=app._observation_id, artifact_id=app._artifact_id, app=app.key,
                             reason_code=reason, message="" if passed else "业务预期未满足" if sufficient else "当前观察不足以判定预期")
            if not passed:
                raise app.case._latched_error
            return ActionResult(ok=True, status="pass", summary="业务预期已核验", data=actual)
        # Poll only observations; a final mismatch registers exactly one assertion.
        app.case.scout.wait(min(200, max(1, int((deadline - time.monotonic()) * 1000))))


def verify_observation(app, observation, expected, *, operator="equal"):
    """Compare a registered fresh observation with a fixed, typed operation."""
    import math
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
    app._guard()
    value, record = app.case._signal(observation)
    if record["app"] != app.key:
        raise ScriptAbort("观察来自其他应用", reason_code="observation_value_mismatch", status="blocked")
    if operator in {"equal", "not_equal"}:
        passed = type(value) is type(expected) and (value == expected if operator == "equal" else value != expected)
    elif operator in {"contains_all", "contains_any"}:
        if type(value) is not str or type(expected) is not list or not expected or any(type(item) is not str or not item for item in expected):
            raise ScriptAbort("文字列表比较需要明确的非空文字", reason_code="assertion_invalid", status="blocked")
        passed = all(item in value for item in expected) if operator == "contains_all" else any(item in value for item in expected)
    elif operator == "not_contains":
        if type(value) is not str or type(expected) is not str or not expected:
            raise ScriptAbort("not_contains 需要非空文字", reason_code="assertion_invalid", status="blocked")
        passed = expected not in value
    elif operator == "format":
        import re
        patterns = {"date_present": r"20[0-9]{2}-[0-9]{2}-[0-9]{2}",
                    "usd_conversion_formula": r"1\s*单位美元\s*=\s*(?:[0-9.]+|xx)\s*\S+"}
        if type(value) is not str or type(expected) is not str or expected not in patterns:
            raise ScriptAbort("format 需要文字与受支持的固定格式", reason_code="assertion_invalid", status="blocked")
        passed = re.search(patterns[expected], value) is not None
    elif operator == "length_lte":
        if type(value) is not str or type(expected) is not int or expected < 0:
            raise ScriptAbort("长度比较需要文字与非负整数", reason_code="assertion_invalid", status="blocked")
        passed = len(value) <= expected
    elif operator == "selected_count":
        import re
        if type(value) is not str or type(expected) is not int or expected < 0:
            raise ScriptAbort("计数比较需要明确的非负整数", reason_code="assertion_invalid", status="blocked")
        counts = re.findall(r"已选\s*(\d+)\s*个", value)
        if len(counts) != 1:
            raise ScriptAbort("原生文案缺少唯一已选计数", reason_code="observation_insufficient", status="blocked")
        passed = int(counts[0]) == expected
    elif operator == "contains":
        if type(value) is not str or type(expected) is not str or not expected:
            raise ScriptAbort("contains 需要非空文字预期与文字观察", reason_code="assertion_invalid", status="blocked")
        passed = expected in value
    elif operator == "has_token":
        if type(value) is not str or type(expected) is not str or not expected or len(expected.split()) != 1:
            raise ScriptAbort("has_token 需要单一非空词与文字观察", reason_code="assertion_invalid", status="blocked")
        passed = expected in value.split()
    elif operator in {"lte", "gte"}:
        if any(type(item) not in {int, float} or isinstance(item, float) and not math.isfinite(item)
               for item in (value, expected)):
            raise ScriptAbort("比较需要有限数值，不能用布尔值或字符串", reason_code="assertion_invalid", status="blocked")
        passed = value <= expected if operator == "lte" else value >= expected
    else:
        raise ScriptAbort("不支持的观察比较符", reason_code="assertion_invalid", status="blocked")
    app.case._assert(operator, "pass" if passed else "fail", expected=expected, actual=value,
                     observation_id=record["observation_id"], artifact_id=record.get("artifact_id", ""),
                     app=app.key, _observed_object=record.get("object"),
                     reason_code="" if passed else "assertion_failed", message="" if passed else "业务预期未满足")
    if not passed:
        raise app.case._latched_error
    return ActionResult(ok=True, status="pass", summary="真实观察已核验", data={"value": value, "operator": operator})
