"""Web 页 DOM 快照 → 协议 `accessibility_json` 节点列表（非安卓 UI hierarchy）。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mino_scout.tools.keep_alive.log import SLog
from mino_scout.platform.web.playwright_context import (
    frame_chain_from_params,
    frame_selectors_of,
    resolve_aria_root,
    resolve_locator_scope,
    resolve_frame,
)
from mino_scout.platform.web.playwright_hub import get_hub
from mino_scout.platform.web.web_focus import evaluate_web_focus, mark_focused_node

TAG = "DomHierarchy"

_JS_COLLECT = Path(__file__).with_name("dom_collect.js").read_text(encoding="utf-8").strip()


@dataclass
class DomDump:
    ok: bool
    nodes: list[dict[str, Any]]
    error: str = ""
    elapsed_ms: int = 0
    web_focus: dict[str, Any] | None = None
    aria_snapshot: str = ""
    tabs: list[dict[str, Any]] | None = None
    observation: dict[str, Any] | None = None


_FRAME_NODE_BUDGET = 480


def _origin(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    return parsed.scheme, parsed.netloc


def _frame_geometry(frame: Any) -> tuple[str, dict[str, float] | None]:
    try:
        element = frame.frame_element()
        box = element.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return "hidden", None
        info = element.evaluate("""e => {
            let axis=true;
            for(let p=e;p;p=p.parentElement || p.getRootNode()?.host) {
                const s=getComputedStyle(p),t=s.transform;
                if(t && t!=='none') {
                    const m=new DOMMatrixReadOnly(t);
                    if(!m.is2D || Math.abs(m.b)>1e-7 || Math.abs(m.c)>1e-7 || m.a<=0 || m.d<=0) axis=false;
                }
                if(s.rotate && s.rotate!=='none' && s.rotate!=='0deg') axis=false;
            }
            return {x:e.clientLeft,y:e.clientTop,width:e.offsetWidth,height:e.offsetHeight,axis};
        }""") or {}
        # Rotation in an ancestor frame also changes this frame's coordinate basis.
        parent = getattr(frame, "parent_frame", None)
        if parent is not None and getattr(parent, "parent_frame", None) is not None:
            parent_state, _ = _frame_geometry(parent)
            if parent_state != "ok":
                return parent_state, None
        if info.get("axis") is False:
            return "transformed", None
        sx = float(box["width"]) / float(info.get("width") or box["width"])
        sy = float(box["height"]) / float(info.get("height") or box["height"])
        return "ok", {"x": float(box["x"]) + float(info.get("x") or 0)*sx,
                      "y": float(box["y"]) + float(info.get("y") or 0)*sy,
                      "sx": sx, "sy": sy}
    except Exception:
        return "detached", None


def _frame_offset(frame: Any) -> tuple[str, tuple[float, float] | None]:
    state, geometry = _frame_geometry(frame)
    return state, (geometry["x"], geometry["y"]) if geometry else None


def _frame_clips(frame: Any) -> list[tuple[Any, dict[str, float], dict[str, float]]]:
    clips = []
    node = frame
    seen: set[int] = set()
    while getattr(node, "parent_frame", None) is not None:
        if id(node) in seen:
            raise ValueError("frame cycle")
        seen.add(id(node))
        element = node.frame_element()
        local = element.evaluate("""e => {
            const r=e.getBoundingClientRect(),sx=r.width/e.offsetWidth,sy=r.height/e.offsetHeight;
            const clip={left:Math.max(0,r.left+e.clientLeft*sx),top:Math.max(0,r.top+e.clientTop*sy),
                right:Math.min(innerWidth,r.left+(e.clientLeft+e.clientWidth)*sx),
                bottom:Math.min(innerHeight,r.top+(e.clientTop+e.clientHeight)*sy)};
            let visible=true;
            for(let p=e;p;p=p.parentElement || p.getRootNode()?.host) {
                const s=getComputedStyle(p),pr=p.getBoundingClientRect();
                if(p.hidden || p.getAttribute('aria-hidden')==='true' || s.display==='none' || ['hidden','collapse'].includes(s.visibility) || Number(s.opacity)===0) visible=false;
                if(p!==e && ['hidden','clip','auto','scroll'].includes(s.overflowX)) {
                    clip.left=Math.max(clip.left,pr.left);clip.right=Math.min(clip.right,pr.right);
                }
                if(p!==e && ['hidden','clip','auto','scroll'].includes(s.overflowY)) {
                    clip.top=Math.max(clip.top,pr.top);clip.bottom=Math.min(clip.bottom,pr.bottom);
                }
            }
            return {...clip,visible};
        }""")
        parent = node.parent_frame
        if getattr(parent, "parent_frame", None) is None:
            transform = {"x":0., "y":0., "sx":1., "sy":1.}
        else:
            state, transform = _frame_geometry(parent)
            if state != "ok" or transform is None:
                raise ValueError("parent geometry unknown")
        mapped = {k: float(local[k])*transform["sx" if k in {"left","right"} else "sy"] +
                  transform["x" if k in {"left","right"} else "y"] for k in ("left","top","right","bottom")}
        if not local["visible"]:
            mapped["right"] = mapped["left"]
        clips.append((element, transform, mapped))
        node = parent
    return clips


def _position_frame_nodes(frame: Any, nodes: list[dict[str, Any]]) -> str:
    state, geometry = _frame_geometry(frame)
    if state == "hidden":
        nodes.clear()
        return state
    clips = []
    if geometry is not None:
        try:
            clips = _frame_clips(frame)
        except Exception:
            geometry = None
            state = "transformed"
    kept = []
    points = []
    for node in nodes:
        node["coordinate_space_known"] = geometry is not None
        if geometry is None:
            node.pop("bounds", None)
            node.pop("center", None)
            node.pop("visible_bounds", None)
            kept.append(node)
            continue
        for field in ("bounds", "center", "visible_bounds"):
            values = node.get(field)
            if isinstance(values, (list, tuple)) and len(values) in {2, 4}:
                node[field] = [round(float(v)*geometry["sx" if i%2==0 else "sy"] +
                                     geometry["x" if i%2==0 else "y"]) for i,v in enumerate(values)]
        bounds = node.get("visible_bounds") or node.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            kept.append(node)
            points.append(None)
            continue
        left, top, right, bottom = bounds
        for _, _, clip in clips:
            left=max(left,clip["left"]); top=max(top,clip["top"])
            right=min(right,clip["right"]); bottom=min(bottom,clip["bottom"])
        if right<=left or bottom<=top:
            continue
        node["visible_bounds"] = [round(left),round(top),round(right),round(bottom)]
        node["center"] = [round((left+right)/2),round((top+bottom)/2)]
        points.append(node["center"])
        kept.append(node)
    nodes[:] = kept
    if geometry is not None:
        for element, transform, _ in clips:
            local_points = [None if point is None else [(point[0]-transform["x"])/transform["sx"],
                            (point[1]-transform["y"])/transform["sy"]] for point in points]
            try:
                hits = element.evaluate("""(e,points) => points.map(p=>{
                    if(!p) return null;
                    let hit=e.ownerDocument.elementFromPoint(p[0],p[1]);
                    const seen=new Set();
                    while(hit?.shadowRoot && !seen.has(hit)) {
                        seen.add(hit); const inner=hit.shadowRoot.elementFromPoint(p[0],p[1]);
                        if(!inner || inner===hit) break; hit=inner;
                    }
                    return hit===e;
                })""", local_points)
                for node, hit in zip(nodes,hits):
                    if hit is False:
                        node["occluded"]=True
                        node["receives_events"]=False
            except Exception:
                for node in nodes:
                    node["receives_events"]=None
                state="hit_test_unknown"
    return state


def _shift_nodes(nodes: list[dict[str, Any]], dx: float, dy: float) -> None:
    for node in nodes:
        bounds = node.get("bounds")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            node["bounds"] = [int(bounds[0] + dx), int(bounds[1] + dy),
                              int(bounds[2] + dx), int(bounds[3] + dy)]
        center = node.get("center")
        if isinstance(center, (list, tuple)) and len(center) == 2:
            node["center"] = [int(center[0] + dx), int(center[1] + dy)]


def _annotate_frame(nodes: list[dict[str, Any]], selectors: list[str], frame: Any) -> None:
    prefix = " > ".join(selectors)
    for node in nodes:
        inner = str(node.get("frame_path") or "")
        node["frame_path"] = f"{prefix} > {inner}" if inner else prefix
        node["frame_selectors"] = list(selectors)
        try:
            node["frame_url"] = str(frame.url or "")
        except Exception:
            node["frame_url"] = ""
        child_origin = _origin(getattr(frame, "url", ""))
        parent_origin = _origin(getattr(getattr(frame, "parent_frame", None), "url", ""))
        node["cross_origin"] = child_origin != parent_origin if child_origin and parent_origin else None


def _collect_cross_origin_frames(
    page: Any,
    nodes: list[dict[str, Any]],
    observation: dict[str, Any],
    *, root_frame: Any = None, scope_root: Any = None,
) -> None:
    """逐文档采集所有子 frame；URL 不用于判断文档是否可读取。"""
    selectors_cache: dict[int, list[str]] = {}
    frames_collected = 0
    frames_failed: list[str] = []
    frames_invisible: list[str] = []
    frame_observations: list[dict[str, Any]] = []
    child_missing: list[str] = []
    frames = list(getattr(page, "frames", []) or [])
    context_counts: dict[int, int] = {}
    for frame in frames:
        parent = getattr(frame, "parent_frame", None)
        if parent is None:
            continue
        if root_frame is not None:
            ancestor = parent
            seen: set[int] = set()
            while ancestor is not None and ancestor is not root_frame and id(ancestor) not in seen:
                seen.add(id(ancestor))
                ancestor = getattr(ancestor, "parent_frame", None)
            if ancestor is not root_frame:
                continue
        if scope_root is not None:
            direct = frame
            while getattr(direct, "parent_frame", None) is not root_frame:
                direct = getattr(direct, "parent_frame", None)
                if direct is None:
                    break
            if direct is None:
                continue
            try:
                included = scope_root.evaluate("""(root,e) => {
                    for(let p=e;p;p=p.parentElement || p.getRootNode()?.host) if(p===root) return true;
                    return false;
                }""", direct.frame_element())
            except Exception:
                child_missing.append("frame_scope_unknown")
                continue
            if not included:
                continue
        context_counts[id(parent)] = context_counts.get(id(parent),0)+1
        selectors = frame_selectors_of(frame, selectors_cache)
        if not selectors:
            frames_failed.append(str(getattr(frame, "url", "") or "")[:200])
            continue
        state, geometry = _frame_geometry(frame)
        if state == "detached":
            frames_failed.append(str(getattr(frame, "url", "") or "")[:200])
            continue
        if state == "hidden":
            frames_invisible.append(str(getattr(frame, "url", "") or "")[:200])
            continue
        try:
            raw = frame.evaluate(_JS_COLLECT)
        except Exception as exc:
            SLog.w(TAG, f"cross-origin frame collect failed {selectors}: {exc}")
            frames_failed.append(str(getattr(frame, "url", "") or "")[:200])
            continue
        data = raw if isinstance(raw, dict) else {"nodes": raw or []}
        frame_nodes = [n for n in data.get("nodes") or [] if isinstance(n, dict)]
        coordinate_state = _position_frame_nodes(frame, frame_nodes)
        if coordinate_state != "ok":
            child_missing.append("frame_coordinates_unknown")
        _annotate_frame(frame_nodes, selectors, frame)
        remaining = max(0, _FRAME_NODE_BUDGET - len(nodes))
        if len(frame_nodes) > remaining:
            observation["truncated"] = True
            frame_nodes = frame_nodes[:remaining]
        nodes.extend(frame_nodes)
        child_obs = dict(data.get("observation") or {})
        _annotate_frame(child_obs.get("collections") or [], selectors, frame)
        _annotate_frame(child_obs.get("scroll_containers") or [], selectors, frame)
        for key in ("collections", "scroll_containers"):
            merged = list(observation.get(key) or []) + list(child_obs.get(key) or [])
            observation[key] = merged[:80]
            if len(merged)>80:
                child_missing.append(key+"_limit")
        frame_observations.append({"frame_selectors": selectors, **child_obs})
        if int(child_obs.get("frame_count") or 0)>sum(1 for f in frames if getattr(f,"parent_frame",None) is frame):
            child_missing.append("frame_unattached")
        child_missing.extend(str(m) for m in child_obs.get("missing", []) if m != "frame_pending")
        if child_obs.get("truncated"):
            observation["truncated"] = True
        frames_collected += 1
    observation_root=root_frame or getattr(page,"main_frame",None)
    if int(observation.get("frame_count") or 0)>context_counts.get(id(observation_root),0):
        child_missing.append("frame_unattached")
    missing = [m for m in observation.get("missing") or [] if m not in {"cross_origin_frame", "frame_pending"}]
    if frames_failed:
        missing.append("cross_origin_frame")
    observation["missing"] = list(dict.fromkeys(missing + child_missing))
    observation["frame_observations"] = frame_observations
    observation["frames_collected"] = frames_collected
    observation["frames_hidden"] = len(frames_invisible)
    observation["frame_errors"] = frames_failed
    observation["complete"] = not observation.get("truncated") and not observation["missing"]
    observation["node_count"] = len(nodes)
    observation["cross_origin_frames"] = frames_collected
    observation["cross_origin_frame_errors"] = frames_failed
    observation["cross_origin_frames_hidden"] = len(frames_invisible)


def _aria_snapshot_text(page: Any, params: dict[str, Any] | None, *, max_chars: int) -> str:
    if not params or not params.get("include_aria_snapshot", True):
        return ""
    cap = max(500, min(int(params.get("aria_max_chars") or max_chars), 24_000))
    try:
        root = resolve_aria_root(page, params)
        snap = root.aria_snapshot()
        text = str(snap or "").strip()
    except Exception as exc:
        SLog.d(TAG, f"aria_snapshot skipped: {exc}")
        return ""
    if len(text) > cap:
        return text[:cap]
    return text


def dump_dom_nodes(
    *,
    sn: str,
    run_id: str = "",
    params: dict[str, Any] | None = None,
    actor: str = "",
    context_id: str = "",
    page_id: str = "",
) -> DomDump:
    t0 = time.time()
    hub = get_hub()
    page = hub.current_page(
        str(sn or ""), run_id=str(run_id or ""), actor=str(actor or ""),
        context_id=str(context_id or ""), page_id=str(page_id or ""),
    )
    if page is None:
        return DomDump(
            ok=False,
            nodes=[],
            error=f"web 槽无打开页面 sn={sn} run_id={run_id or '(empty)'}",
            elapsed_ms=int((time.time() - t0) * 1000),
        )
    p = dict(params or {})
    web_focus = evaluate_web_focus(page)
    scope_chain = frame_chain_from_params(p)
    scope_frame = page.main_frame if hasattr(page, "main_frame") else None
    if scope_chain:
        scope_frame = resolve_frame(page, scope_chain)
        if scope_frame is None:
            return DomDump(
                ok=False,
                nodes=[],
                error="iframe 未找到: " + " > ".join(scope_chain),
                elapsed_ms=int((time.time() - t0) * 1000),
            )
    scope = None
    try:
        if p.get("scope_css") or p.get("related_to_css") or p.get("shadow_host_css"):
            scope = resolve_locator_scope(page, p)
            raw = scope.evaluate("(root) => (" + _JS_COLLECT + ")({root})")
        else:
            raw = scope_frame.evaluate(_JS_COLLECT) if scope_frame is not None else page.evaluate(_JS_COLLECT)
    except Exception as exc:
        SLog.w(TAG, f"dom evaluate failed sn={sn}: {exc}")
        return DomDump(
            ok=False,
            nodes=[],
            error=f"DOM 采集失败: {exc}",
            elapsed_ms=int((time.time() - t0) * 1000),
        )
    data = raw if isinstance(raw, dict) else {"nodes": raw or []}
    nodes = [n for n in data.get("nodes") or [] if isinstance(n, dict)]
    observation = dict(data.get("observation") or {})
    if scope_chain:
        state = _position_frame_nodes(scope_frame, nodes)
        if state != "ok":
            observation.setdefault("missing", []).append("frame_coordinates_unknown")
        if state != "ok":
            observation["frame_scope_hidden"] = state == "hidden"
        _annotate_frame(nodes, scope_chain, scope_frame)
        _annotate_frame(observation.get("collections") or [], scope_chain, scope_frame)
        _annotate_frame(observation.get("scroll_containers") or [], scope_chain, scope_frame)
        observation["frame_scope"] = list(scope_chain)
        observation["node_count"] = len(nodes)
    _collect_cross_origin_frames(page, nodes, observation,
                                 root_frame=scope_frame if scope_chain or scope is not None else None,
                                 scope_root=scope)
    mark_focused_node(nodes, web_focus)
    aria = _aria_snapshot_text(page, p, max_chars=int(p.get("aria_max_chars") or 6000))
    tabs = hub.list_tabs(
        str(sn or ""), run_id=str(run_id or ""), actor=str(actor or ""),
        context_id=str(context_id or ""), page_id=str(page_id or ""),
    ) if p.get("include_tabs") else None
    try:
        page_url = str(page.url or "").strip()
    except Exception:
        page_url = ""
    if page_url:
        nodes.insert(
            0,
            {
                "resource_id": "__page__",
                "class": "document:html",
                "text": "",
                "content_desc": page_url[:500],
                "url": page_url,
                "page_url": page_url,
                "href": page_url,
                "clickable": False,
                "editable": False,
                "bounds": [0, 0, 0, 0],
                "center": [0, 0],
            },
        )
    observation["node_count"] = len(nodes)
    elapsed = int((time.time() - t0) * 1000)
    SLog.i(TAG, f"dom dump sn={sn} nodes={len(nodes)} aria={len(aria)} ms={elapsed}")
    return DomDump(
        ok=True,
        nodes=nodes,
        elapsed_ms=elapsed,
        web_focus=web_focus,
        aria_snapshot=aria,
        tabs=tabs,
        observation=observation,
    )
