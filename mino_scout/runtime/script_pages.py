"""Page definitions, anchor matching and locator evidence from an existing observation."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from mino_scout.runtime.script_contract import ScriptAbort
from mino_scout.runtime.script_yaml import parse_yaml


def pages_from_snapshot(files):
    pages = {}
    for name, data in files.items():
        parts = Path(name).parts
        if parts[0] != "pages" or Path(name).suffix not in {".yaml", ".yml"}:
            continue
        if len(parts) < 3:
            raise ValueError("page_layout_invalid")
        page = parse_yaml(data.decode("utf-8"))
        if not isinstance(page, dict):
            raise ValueError("page_invalid")
        pages.setdefault(parts[1], {})[str(page.get("page_key") or Path(name).stem)] = page
    return pages


def _load_pages(root: Path) -> dict[str, dict[str, dict]]:
    """pages/<APP_KEY>/<page>.yaml → {APP_KEY: {page_key: 文档}}。"""
    pages: dict[str, dict[str, dict]] = {}
    folder = root / "pages"
    if not folder.is_dir():
        return pages
    for path in sorted(folder.rglob("*")):
        if path.suffix.lower() not in {".yaml", ".yml"} or not path.is_file():
            continue
        parts = path.relative_to(folder).parts
        if len(parts) < 2:
            raise ScriptAbort(f"页面文件要放在 pages/<APP_KEY>/ 下：{path.name}", reason_code="script_failed")
        document = parse_yaml(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ScriptAbort(f"页面文件不是映射：{path.name}", reason_code="script_failed")
        key = str(document.get("page_key") or path.stem)
        pages.setdefault(parts[0], {})[key] = document
    return pages


def _visible_nodes(page: dict) -> list[dict[str, Any]]:
    """这一屏的结构化节点；没有时返回空列表，调用方退回文字锚点。"""
    nodes = page.get("_live_nodes") if isinstance(page.get("_live_nodes"), list) else []
    return [n for n in nodes if isinstance(n, dict)]


def _anchors_match(page: dict, text: str) -> bool:
    """页面锚点命中判定。

    states[].anchors 里的一组全部出现才算在这一页（老规则，保留）。
    另外支持两种更具体的形式，缺参数时再用它们：
      states[].any   —— 任一出现即可
      states[].nodes —— [{kind, value}]，按界面节点精确比对
    """
    states = page.get("states") if isinstance(page.get("states"), list) else []
    checked = False
    for state in states:
        if not isinstance(state, dict):
            continue
        nodes = state.get("nodes") if isinstance(state.get("nodes"), list) else []
        if nodes:
            checked = True
            visible = _visible_nodes(page)
            required = []
            for row in nodes:
                if not isinstance(row, dict):
                    continue
                kind = str(row.get("kind") or "")
                value = str(row.get("value") or "").strip()
                if not value:
                    continue
                key = {"resource_id": "resource_id", "text": "text", "content_desc": "content_desc", "class": "class"}.get(kind)
                if not key:
                    continue
                required.append((key, value))
            if required and all(any(value == str(node.get(key) or "") for node in visible) for key, value in required):
                return True
            if visible:
                continue
        anchors_any = [str(item) for item in (state.get("any") or []) if str(item).strip()]
        if anchors_any:
            checked = True
            if any(anchor in text for anchor in anchors_any):
                return True
            continue
        anchors = [str(item) for item in (state.get("anchors") or []) if str(item).strip()]
        if not anchors:
            continue
        checked = True
        if all(anchor in text for anchor in anchors):
            return True
    if not checked:
        raise ScriptAbort("页面没有锚点", reason_code="page_mismatch")
    return False


_LOCATOR_KEYS = ("resource_id", "text", "content_desc", "class", "role", "clickable", "editable",
                 "enabled", "visible", "attached", "in_viewport", "occluded", "receives_events", "readonly", "scrollable", "business_key", "expanded", "coordinate_space_known", "checked", "checked_known", "selected", "focused", "value", "sensitive",
                 "frame_path", "frame_url", "cross_origin", "node_ref", "snapshot_id")


def _locator_nodes(fields: dict) -> list[dict[str, Any]]:
    """界面树里写页面定位要用的字段。沿用本次 hierarchy 已经读到的节点，不另采一份。

    没有文案的可点控件（图片按钮、贴图）也留下，带上 class 和 bounds。
    """
    raw = fields.get("nodes")
    if not isinstance(raw, list):
        extra = fields.get("extra") if isinstance(fields.get("extra"), dict) else {}
        raw = extra.get("nodes")
    if not isinstance(raw, list):
        return []
    nodes: list[dict[str, Any]] = []
    framed: list[dict[str, Any]] = []
    for node in raw:
        if not isinstance(node, dict):
            continue
        row: dict[str, Any] = {}
        for key in _LOCATOR_KEYS:
            if key == "value" and (node.get("sensitive") or node.get("secret_value")):
                continue
            value = node.get(key)
            if key == "value" and isinstance(value, str):
                row[key] = value[:160]
            elif isinstance(value, bool):
                row[key] = value
            elif isinstance(value, str) and value.strip():
                row[key] = value.strip()[:160]
            elif key == "value" and type(value) in {int, float}:
                row[key] = value
        if isinstance(node.get("related_targets"), list):
            row["related_targets"] = node["related_targets"][:32]
        if type(node.get("row_index")) is int:
            row["row_index"] = node["row_index"]
        selectors = node.get("frame_selectors")
        if isinstance(selectors, (list, tuple)):
            cleaned = [str(item).strip()[:200] for item in selectors if str(item).strip()]
            if cleaned:
                row["frame_selectors"] = cleaned[:8]
        if isinstance(node.get("visible_bounds"), list):
            row["visible_bounds"] = node["visible_bounds"]
        bounds = node.get("bounds")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4 and all(isinstance(n, (int, float)) for n in bounds):
            row["bounds"] = [int(n) for n in bounds]
        labeled = bool(row.get("resource_id") or row.get("text") or row.get("content_desc") or row.get("class"))
        if not (labeled or row.get("clickable") or row.get("editable")):
            continue
        if row.get("frame_selectors"):
            # iframe 内控件单独留额度，避免被主文档节点挤掉。
            if len(framed) < 80:
                framed.append(row)
            continue
        if len(nodes) < 160:
            nodes.append(row)
    nodes.extend(framed)
    return nodes


def _hierarchy_evidence(fields: dict, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    if nodes:
        evidence["nodes"] = nodes
        return evidence
    raw = str(fields.get("hierarchy_text") or "")
    if not raw:
        extra = fields.get("extra") if isinstance(fields.get("extra"), dict) else {}
        raw = str(extra.get("hierarchy_text") or "")
    if raw.strip():
        evidence["hierarchy_text"] = raw[:8000]
    return evidence


def _visible_text(fields: dict) -> str:
    chunks = [str(fields.get("hierarchy_text") or fields.get("text") or "")]
    nodes = fields.get("nodes")
    if not isinstance(nodes, list):
        extra = fields.get("extra") if isinstance(fields.get("extra"), dict) else {}
        nodes = extra.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict):
                chunks.extend(str(node.get(key) or "") for key in ("text", "content_desc", "label", "name"))
            else:
                chunks.append(str(node))
    return "\n".join(bit for bit in chunks if bit)
