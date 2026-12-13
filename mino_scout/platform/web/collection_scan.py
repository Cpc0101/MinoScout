"""Bounded, source-keyed traversal through the existing Scout browser lane."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any


_SAMPLE = r"""(root,p) => {
    const nodes=root.querySelectorAll(p.row_css);
    if(nodes.length>p.row_limit) throw new Error('row_limit');
    const rows=Array.from(nodes);
    const box=root.getBoundingClientRect();
    const visible=e=>{
        const r=e.getBoundingClientRect();
        let left=Math.max(0,r.left),top=Math.max(0,r.top),right=Math.min(innerWidth,r.right),bottom=Math.min(innerHeight,r.bottom);
        for(let n=e;n;n=n.parentElement || n.getRootNode()?.host) {
            const s=getComputedStyle(n),b=n.getBoundingClientRect();
            if(n.hidden || n.getAttribute('aria-hidden')==='true' || s.display==='none' || ['hidden','collapse'].includes(s.visibility) || Number(s.opacity)===0) return false;
            if(n!==e && ['auto','scroll','hidden','clip'].includes(s.overflowX)) {left=Math.max(left,b.left);right=Math.min(right,b.right);}
            if(n!==e && ['auto','scroll','hidden','clip'].includes(s.overflowY)) {top=Math.max(top,b.top);bottom=Math.min(bottom,b.bottom);}
        }
        return right>left && bottom>top;
    };
    const observed=rows.filter(visible).map(e=>({key:e.getAttribute(p.key_attribute),index:Number(e.getAttribute('aria-rowindex') || e.getAttribute('aria-posinset')) || null}));
    return {rows:observed,revision:p.revision_attribute ? root.getAttribute(p.revision_attribute):null,
        busy:root.getAttribute('aria-busy')==='true' || !!root.querySelector('[aria-busy="true"]'),
        mounted_count:rows.length,root_visible:visible(root),root_size:[box.width,box.height]};
}"""


def scan_collection(app: Any, *, scope_css: str, row_css: str, expected_keys: list[str],
                    key_attribute: str = "data-row-key", scroll_css: str = "",
                    next_page_css: str = "", busy_css: str = "",
                    revision_attribute: str = "", frame: Any = None,
                    timeout_ms: int = 60000, settle_ms: int = 200,
                    max_steps: int = 500, max_pages: int = 100) -> Any:
    from mino_scout.platform.web.playwright_context import resolve_locator_scope
    from mino_scout.platform.web.playwright_hub import get_hub
    from mino_scout.runtime.script_contract import ActionResult, ScriptAbort, _frame_chain

    def invalid(message: str) -> None:
        raise ScriptAbort(message, reason_code="data_binding_invalid", status="blocked")

    if app._platform != "web":
        invalid("集合扫描仅支持 Web")
    if not isinstance(scope_css, str) or not scope_css.strip() or not isinstance(row_css, str) or not row_css.strip():
        invalid("集合扫描需要明确的容器和行选择器")
    if not isinstance(expected_keys, list) or len(expected_keys) > 10000 or any(not isinstance(k, str) or not k or len(k)>1024 for k in expected_keys):
        invalid("expected_keys 必须为最多 10000 个非空业务 key 的列表")
    if any(not isinstance(v, str) for v in (scroll_css,next_page_css,busy_css,revision_attribute,key_attribute)):
        invalid("组件选择器和属性必须是字符串")
    expected = set(expected_keys)
    if len(expected) != len(expected_keys):
        invalid("预期业务 key 不允许重复")
    for attr in (key_attribute, revision_attribute):
        if attr and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]*", attr):
            invalid("非法业务 key 或版本属性")
    if not key_attribute:
        invalid("缺少业务 key 属性")
    for value, low, high in ((timeout_ms,1000,300000), (settle_ms,100,5000), (max_steps,1,5000), (max_pages,1,1000)):
        if type(value) is not int or not low <= value <= high:
            invalid("扫描时间或步数超出允许范围")
    if settle_ms >= timeout_ms:
        invalid("稳定窗口必须小于扫描超时")
    app._guard()
    app._require_channel()
    hub = get_hub()
    page = hub.current_page(app._sn, run_id=app.run_id, actor=app._actor,
                                  context_id=app._context_id, page_id=app._page_id)
    if page is None:
        invalid("集合扫描缺少 Chromium 会话")
    chain = _frame_chain(frame)
    identity = {"frame_path":chain} if chain else {}
    started = time.monotonic()
    deadline = started + timeout_ms / 1000
    seen: dict[str, dict[str, Any]] = {}
    evidence: list[dict[str, Any]] = []
    revision: str | None = None
    steps = 0
    page_number = 1

    def guard() -> None:
        app._guard()
        if hub.current_page(app._sn, run_id=app.run_id, actor=app._actor,
                            context_id=app._context_id, page_id=app._page_id) is not page:
            raise ScriptAbort("集合扫描 Page 租约已变化", reason_code="component_page_changed", status="blocked")
        if time.monotonic() >= deadline:
            raise ScriptAbort("集合扫描超时，覆盖不完整", reason_code="collection_scan_timeout", status="blocked")

    def sample() -> dict[str, Any]:
        guard()
        scope = resolve_locator_scope(page, {**identity,"scope_css":scope_css})
        data = scope.evaluate(_SAMPLE, {"row_css":row_css,"key_attribute":key_attribute,
                                      "revision_attribute":revision_attribute,"row_limit":10000})
        if busy_css:
            busy = resolve_locator_scope(page, identity).locator(busy_css)
            count=int(busy.count())
            if count>256:
                invalid("loading 选择器范围过大")
            data["busy"] = data["busy"] or any(busy.nth(i).is_visible() for i in range(count))
        if not data["root_visible"]:
            invalid("集合容器不可见")
        if revision_attribute and data["revision"] is None:
            invalid("集合缺少指定的版本属性")
        keys = [row["key"] for row in data["rows"]]
        if any(key is None or key == "" for key in keys) or len(set(keys)) != len(keys):
            invalid("可见行缺少业务 key 或存在重复 key")
        return data

    def stable(previous: str | None = None) -> tuple[dict[str, Any], str]:
        last = None
        stable_since = time.monotonic()
        while True:
            data = sample()
            signature = json.dumps(data, ensure_ascii=False, sort_keys=True)
            if signature != last or data["busy"] or signature == previous:
                stable_since = time.monotonic()
            last = signature
            if not data["busy"] and signature != previous and time.monotonic()-stable_since >= settle_ms/1000:
                return data, signature
            time.sleep(min(.05, max(0., deadline-time.monotonic())))

    def scroll_container() -> dict[str, Any] | None:
        guard()
        tree = app.hierarchy(frame=frame, scope_css=scroll_css or scope_css)
        containers = tree.data.get("observation", {}).get("scroll_containers", [])
        if scroll_css:
            root=resolve_locator_scope(page,{**identity,"scope_css":scroll_css})
            ref=root.evaluate("""root => {
                for(const [ref,entry] of window.__minoObservation?.elements || []) if(entry.el===root) return ref;
                return null;
            }""")
            containers=[c for c in containers if c["node_ref"]==ref]
        if len(containers) > 1:
            invalid("多个滚动容器，请指定唯一 scroll_css")
        return containers[0] if containers else None

    def move(container: dict[str, Any], delta: int) -> None:
        nonlocal steps
        guard()
        if steps >= max_steps:
            raise ScriptAbort("集合扫描达到步数上限", reason_code="collection_scan_limit", status="blocked")
        app.scroll_node(container, delta_y=max(-100000,min(100000,delta)))
        steps += 1

    def record(data: dict[str, Any]) -> None:
        nonlocal revision
        current_revision = data["revision"]
        if revision_attribute:
            if revision is None:
                revision = current_revision
            elif revision != current_revision:
                invalid("扫描期间集合版本变化，不能合并覆盖证据")
        keys = [row["key"] for row in data["rows"]]
        unexpected = set(keys)-expected
        if unexpected:
            invalid("发现预期列表之外的业务 key")
        observation_id = "obs_"+uuid.uuid4().hex
        app._begin_action("hierarchy", {"scope_css":scope_css,"frame_path":chain})
        guard()
        app._observation_id, app._artifact_id = observation_id, ""
        result = ActionResult(ok=True, status="pass", summary="已读取集合扫描片段", data={
            "rows":data["rows"],"page":page_number,"revision":current_revision,"observation_id":observation_id})
        app._report("hierarchy", result, "playwright", 0, extra={"observation_id":observation_id})
        evidence.append({"observation_id":observation_id,"page":page_number,
                         "keys_sha256":hashlib.sha256(json.dumps(keys,ensure_ascii=False).encode()).hexdigest()})
        for row in data["rows"]:
            if row["key"] not in seen:
                seen[row["key"]] = {"key":row["key"],"index":row["index"],"page":page_number,"observation_id":observation_id}

    try:
        while True:
            advanced = False
            # The first page can start at an arbitrary scroll offset.
            container = scroll_container()
            while container and container["scroll_top"] > 1:
                move(container, -max(1,int(container["scroll_top"])))
                stable()
                container = scroll_container()
            while True:
                data, signature = stable()
                record(data)
                container = scroll_container()
                if container and container["scroll_top"]+container["client_height"] < container["scroll_height"]-1:
                    move(container, max(1,int(container["client_height"]*.75)))
                    continue
                if not next_page_css:
                    break
                button = resolve_locator_scope(page, identity).locator(next_page_css)
                if int(button.count()) != 1:
                    invalid("下一页控件缺失或不唯一，不能证明分页结束")
                if not button.is_enabled() or button.get_attribute("aria-disabled") == "true":
                    break
                if page_number >= max_pages:
                    raise ScriptAbort("集合扫描达到分页上限", reason_code="collection_scan_limit", status="blocked")
                guard()
                app._web("tap", {**identity,"css":next_page_css,"require_unique":True,"point_policy":"node"})
                page_number += 1
                advanced = True
                stable(previous=signature)
                break
            if advanced:
                continue
            break
        guard()
        missing = sorted(expected-set(seen))
        complete = not missing
        result = ActionResult(ok=complete, status="pass" if complete else "blocked",
                              summary="集合预期 key 已完整观察" if complete else "集合已到末尾但缺少预期 key", data={
            "complete":complete,"expected_count":len(expected),"observed_count":len(seen),
            "missing_keys":missing,"observed_keys":sorted(seen),"rows":list(seen.values()),
            "pages":page_number,"scroll_steps":steps,"revision":revision,
            "consistency":"revision_bound" if revision_attribute else "observed_over_scan_interval",
            "expected_keys_sha256":hashlib.sha256(json.dumps(sorted(expected),ensure_ascii=False).encode()).hexdigest(),
            "evidence":evidence,"elapsed_ms":int((time.monotonic()-started)*1000)})
        app._report("collection_scan", result, "playwright", result.data["elapsed_ms"])
        if not complete:
            raise ScriptAbort(result.summary, reason_code="collection_coverage_incomplete", status="blocked", details=result.data)
        return result
    except ScriptAbort as exc:
        if exc.reason_code != "collection_coverage_incomplete":
            partial = {"complete":False,"observed_keys":sorted(seen),"missing_keys":sorted(expected-set(seen)),
                       "pages":page_number,"scroll_steps":steps,"evidence":evidence,"reason_code":exc.reason_code}
            app._report("collection_scan", ActionResult(ok=False,status="blocked",summary=str(exc),data=partial),
                        "playwright",int((time.monotonic()-started)*1000))
        raise
    except Exception as exc:
        partial = {"complete":False,"observed_keys":sorted(seen),"missing_keys":sorted(expected-set(seen)),"evidence":evidence}
        app._report("collection_scan", ActionResult(ok=False,status="blocked",summary="集合读取失败",data=partial),
                    "playwright",int((time.monotonic()-started)*1000))
        raise ScriptAbort("集合读取失败",reason_code="observation_insufficient",status="blocked",details=partial) from exc
