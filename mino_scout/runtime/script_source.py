"""Resolve a script's CASE_SOURCE without importing or executing the script."""
from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mino_scout.case_sources import _column_index
from mino_scout.server_comm.protocol import execution_digest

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


def _bounded_range(value: str) -> str:
    match = re.fullmatch(r'([A-Z]+)([1-9][0-9]*):([A-Z]+)([1-9][0-9]*)', value)
    if not match:
        raise ValueError('source_range_invalid')
    first, start, last, end = match.groups()
    if int(end) < int(start) or int(end) - int(start) >= 10000 or _column_index(first) > _column_index(last):
        raise ValueError('source_range_invalid')
    return value


def _native_binding(value):
    fields = {'kind', 'url', 'case_id', 'source_read_id', 'content_sha256', 'source_text', 'source_text_hash'}
    if set(value) - {'requirement_id'} != fields:
        raise ValueError('source_native_binding_invalid')
    for key in ('source_read_id', 'case_id', 'url'):
        if not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > 4096:
            raise ValueError('source_native_identity_invalid')
    link = urlsplit(value['url'])
    if link.username or link.password:
        raise ValueError('source_native_credentials_not_accepted')
    raw = value['source_text']
    if (not isinstance(raw, dict) or set(raw) != {'case_id', *GROUPS}
            or any(not isinstance(v, str) or len(v) > 60000 for v in raw.values())
            or raw['case_id'] != value['case_id'] or not raw['expectations'].strip()):
        raise ValueError('source_native_text_invalid')
    if any(not isinstance(value[k], str) or not CONTENT_SHA256.fullmatch(value[k]) for k in ('content_sha256', 'source_text_hash')):
        raise ValueError('source_native_hash_invalid')
    if execution_digest(raw) != value['source_text_hash']:
        raise ValueError('source_native_text_hash_mismatch')
    requirement = value.get('requirement_id')
    if requirement is not None and (not isinstance(requirement, str) or not REQUIREMENT_ID.fullmatch(requirement)):
        raise ValueError('source_native_requirement_invalid')


def validate_binding(value: dict) -> None:
    if isinstance(value, dict) and value.get('kind') == 'native_snapshot':
        _native_binding(value)
        return
    if not isinstance(value, dict) or value.get("kind") != "feishu_sheet":
        raise ValueError("CASE_SOURCE.kind must be native_snapshot or the legacy feishu_sheet identity")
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


def snapshot_source(binding: dict, raw: dict, script_id: str, *, source_read_id='', content_hash='') -> dict:
    if raw.get('case_id') != binding['case_id']:
        raise ValueError('source_case_mismatch')
    snapshot = {'case_id': script_id, 'source': {
        'url': binding['url'], 'revision': execution_digest(raw), 'binding': dict(binding),
        'text': dict(raw), 'requirement_id': binding.get('requirement_id', ''),
        'source_read_id': source_read_id, 'source_content_hash': content_hash,
        'source_text_hash': execution_digest(raw), 'transport': 'frozen_native_snapshot'}}
    snapshot.update({key: _clauses(raw[key], prefix) for key, prefix in GROUPS.items()})
    if not snapshot['expectations']:
        raise ValueError('source_expectations_required')
    return snapshot


def fetch_source(binding: dict, node_id: str, script_id: str, *, execution_contract=None) -> dict:
    validate_binding(binding)
    contract = execution_contract or {}
    if binding['kind'] == 'native_snapshot':
        if contract and (binding['source_read_id'] != contract['source_read_id']
                         or binding['content_sha256'] != contract['source_content_hash']):
            raise ValueError('source_native_receipt_mismatch')
        raw = binding['source_text']
        read_id, content_hash = binding['source_read_id'], binding['content_sha256']
    elif contract:
        raw = contract['source_text']
        read_id, content_hash = contract['source_read_id'], contract['source_content_hash']
    else:
        raise ValueError('source_agent_native_snapshot_required')
    return snapshot_source(binding, raw, script_id, source_read_id=read_id, content_hash=content_hash)


def load_source(path: Path, node_id: str, *, source=None, sidecar=None, execution_contract=None) -> dict | None:
    binding = source_binding(ast.parse(path.read_text(encoding="utf-8") if source is None else source))
    if binding is None:
        return None
    if sidecar is not None or source is None and path.with_suffix(".yaml").is_file():
        raise ValueError("CASE_SOURCE and a same-name YAML snapshot cannot coexist; remove the duplicate source snapshot")
    return fetch_source(binding, node_id, path.stem, execution_contract=execution_contract)
