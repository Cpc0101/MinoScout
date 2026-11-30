"""Resolve a script's CASE_SOURCE without importing or executing the script."""
from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mino_scout.case_sources import _bounded_range, _column_index, read_sheets

GROUPS = {"preconditions": "P", "steps": "S", "expectations": "E"}
# A CASE_SOURCE v2 identity is the requirement, not the script directory or the
# environment. Requirement-level checks compare these fields across every case
# implementation so env forks and duplicate rewrites are caught before devices run.
REQUIREMENT_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
CONTENT_SHA256 = re.compile(r"[0-9a-f]{64}")


def source_sidecar_path(path: str | Path) -> str:
    """Snapshot keys always use POSIX separators, including on Windows."""
    return Path(path).with_suffix(".yaml").as_posix()


def source_binding(tree: ast.Module) -> dict | None:
    bindings = []
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(target, ast.Name) and target.id == "CASE_SOURCE" for target in targets):
            bindings.append(node.value)
    if not bindings:
        return None
    if len(bindings) != 1:
        raise ValueError("CASE_SOURCE must be declared exactly once")
    try:
        value = ast.literal_eval(bindings[0])
    except (ValueError, TypeError, SyntaxError):
        raise ValueError("CASE_SOURCE must be a top-level literal dictionary; calls and variable references are not allowed") from None
    validate_binding(value)
    return value


def validate_binding(value: dict) -> None:
    if not isinstance(value, dict) or value.get("kind") != "feishu_sheet":
        raise ValueError("CASE_SOURCE.kind currently supports only feishu_sheet")
    if set(value) - {"kind", "url", "sheet_id", "range", "case_id", "columns", "spreadsheet_token",
                     "requirement_id", "content_sha256"}:
        raise ValueError("CASE_SOURCE contains unsupported fields")
    requirement = value.get("requirement_id")
    if requirement is not None and (not isinstance(requirement, str) or not REQUIREMENT_ID.fullmatch(requirement)):
        raise ValueError("CASE_SOURCE.requirement_id must be a stable identifier such as custom-trade-phase-3")
    content_sha256 = value.get("content_sha256")
    if content_sha256 is not None and (not isinstance(content_sha256, str) or not CONTENT_SHA256.fullmatch(content_sha256)):
        raise ValueError("CASE_SOURCE.content_sha256 must be a lowercase sha256 of the normalized full table")
    link = urlsplit(str(value.get("url") or ""))
    host = link.hostname or ""
    if (link.scheme != "https" or link.username or link.password or link.port not in (None, 443)
            or not (host.endswith(".feishu.cn") or host == "feishu.cn" or host.endswith(".larksuite.com") or host == "larksuite.com")
            or not re.fullmatch(r"/(wiki|sheets)/[A-Za-z0-9_-]+/?", link.path)):
        raise ValueError("CASE_SOURCE.url must be a Feishu wiki or sheets URL")
    explicit_token = value.get("spreadsheet_token")
    if explicit_token is not None:
        if not isinstance(explicit_token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,}", explicit_token):
            raise ValueError("CASE_SOURCE.spreadsheet_token must be a Feishu spreadsheet token")
        path_parts = link.path.strip("/").split("/")
        if len(path_parts) == 2 and path_parts[0] == "sheets" and path_parts[1] != explicit_token:
            raise ValueError("CASE_SOURCE.spreadsheet_token does not match the sheets URL")
    sheet = value.get("sheet_id") or parse_qs(link.query).get("sheet", [""])[0]
    if not isinstance(sheet, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", sheet):
        raise ValueError("CASE_SOURCE must specify sheet_id or a sheet parameter in the URL")
    cell_range = _bounded_range(str(value.get("range") or ""))
    if not isinstance(value.get("case_id"), str) or not value["case_id"].strip():
        raise ValueError("CASE_SOURCE.case_id must specify a stable case ID from the Feishu sheet")
    columns = value.get("columns")
    if not isinstance(columns, dict) or set(columns) != {"case_id", *GROUPS}:
        raise ValueError("CASE_SOURCE.columns must specify column letters for case_id/preconditions/steps/expectations")
    first, last = cell_range.split(":")
    indices = []
    for column in columns.values():
        if not isinstance(column, str) or not re.fullmatch(r"[A-Z]+", column):
            raise ValueError("CASE_SOURCE.columns must use absolute column letters such as A or D")
        index = _column_index(column + "1")
        if not _column_index(first) <= index <= _column_index(last):
            raise ValueError("CASE_SOURCE.columns must be inside range")
        indices.append(index)
    if len(set(indices)) != len(indices):
        raise ValueError("CASE_SOURCE.columns must not reuse the same column")


def canonical_table(table: list[list]) -> list[list[str]]:
    """Normalize a whole sheet read into a stable, environment-independent value.

    Values are stringified and outer whitespace is stripped so the same logical
    source read through OpenAPI or the Feishu CLI hashes identically. Trailing
    wholly empty rows are dropped because they carry no case content.
    """
    rows: list[list[str]] = []
    for row in table:
        if not isinstance(row, list):
            raise ValueError("The Feishu case sheet format is invalid")
        rows.append(["" if cell is None else str(cell).strip() for cell in row])
    while rows and not any(rows[-1]):
        rows.pop()
    return rows


def table_sha256(table: list[list]) -> str:
    canonical = canonical_table(table)
    return hashlib.sha256(json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _clauses(text: str, prefix: str) -> list[dict]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    rows = []
    for number, line in enumerate(lines, 1):
        explicit = re.match(r"^([PSE][1-9][0-9]*)\s*[:：.、]\s*(.+)$", line)
        if explicit:
            key, content = explicit.groups()
            if not key.startswith(prefix):
                raise ValueError("Feishu item ID prefix does not match its column type")
        else:
            key = prefix + str(number)
            content = line
        rows.append({"id": key, "text": content})
    return rows


def fetch_source(binding: dict, node_id: str, script_id: str) -> dict:
    validate_binding(binding)
    link = urlsplit(binding["url"])
    kind, token = link.path.strip("/").split("/")
    explicit_token = binding.get("spreadsheet_token")
    params = {"range": binding["range"],
              "sheet_id": binding.get("sheet_id") or parse_qs(link.query)["sheet"][0],
              # 显式 spreadsheet_token 固定住被读取的表；否则从 wiki 节点解析。
              "spreadsheet_token" if explicit_token else ("wiki_token" if kind == "wiki" else "spreadsheet_token"):
                  explicit_token or token}
    result = read_sheets(node_id, params)
    if result.get("complete") is not True or not isinstance(result.get("table"), list):
        raise ValueError("The full Feishu case source could not be read")
    offset = _column_index(binding["range"].split(":")[0])
    columns = {key: _column_index(value + "1") - offset for key, value in binding["columns"].items()}
    def cell(row, key):
        index = columns[key]
        return str(row[index] if index < len(row) and row[index] is not None else "").strip()
    table = result["table"]
    if any(not isinstance(row, list) for row in table):
        raise ValueError("The Feishu case sheet format is invalid")
    canonical = canonical_table(table)
    full_digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    expected_digest = binding.get("content_sha256")
    if expected_digest and expected_digest != full_digest:
        raise ValueError(
            "CASE_SOURCE.content_sha256 does not match the configured full table: source_content_changed; "
            f"declared={expected_digest}; observed={full_digest}; "
            f"range={binding['range']}; actual_range={result.get('actual_range') or binding['range']}; "
            f"row_count={len(canonical)}. The range may be truncated or the source changed after scripts were written")
    matches = [row for row in table if cell(row, "case_id") == binding["case_id"]]
    if len(matches) != 1:
        raise ValueError("CASE_SOURCE.case_id must match exactly one row in range; current match count: " + str(len(matches)))
    raw = {key: cell(matches[0], key) for key in columns}
    # The revision covers the whole table, not just this row: inserting or
    # removing another case must invalidate snapshots even when this row is unchanged.
    digest = hashlib.sha256(json.dumps({"table": full_digest, "row": raw}, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    snapshot = {"case_id": script_id, "source": {"url": binding["url"], "revision": digest,
        "binding": dict(binding), "fetched_at": datetime.now(timezone.utc).isoformat(),
        "sheet_id": result.get("sheet_id", params["sheet_id"]), "text": raw,
        "requirement_id": binding.get("requirement_id", ""),
        "table_sha256": full_digest,
        "actual_range": result.get("actual_range") or binding["range"],
        "requested_range": binding["range"],
        "row_count": len(canonical)}}
    snapshot.update({key: _clauses(raw[key], prefix) for key, prefix in GROUPS.items()})
    if not snapshot["expectations"]:
        raise ValueError("The Feishu case must include at least one verifiable expectation")
    return snapshot


def load_source(path: Path, node_id: str, *, source=None, sidecar=None) -> dict | None:
    binding = source_binding(ast.parse(path.read_text(encoding="utf-8") if source is None else source))
    if binding is None:
        return None
    if sidecar is not None or source is None and path.with_suffix(".yaml").is_file():
        raise ValueError("CASE_SOURCE and a same-name YAML snapshot cannot coexist; remove the duplicate source snapshot")
    return fetch_source(binding, node_id, path.stem)
