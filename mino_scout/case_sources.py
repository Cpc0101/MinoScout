from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
import re
import zipfile
from xml.etree import ElementTree

MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 10000
NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _column_index(cell):
    letters = re.match(r"[A-Z]+", cell or "")
    if letters is None:
        raise ValueError("source_cell_reference_invalid")
    index = 0
    for letter in letters.group():
        index = index * 26 + ord(letter) - ord("A") + 1
    if index > 256:
        raise ValueError("source_column_limit_exceeded")
    return index - 1


def _column_name(index):
    value, name = index + 1, ''
    while value:
        value, digit = divmod(value - 1, 26)
        name = chr(ord('A') + digit) + name
    return name


def xlsx_table(content, worksheet):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len({item.filename for item in members}) != len(members) or sum(item.file_size for item in members) > 40 * MAX_BYTES:
            raise ValueError("source_xlsx_size_invalid")
        if any(item.filename.endswith("vbaProject.bin") for item in members):
            raise ValueError("source_macros_unsupported")
        book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        sheets = book.findall("s:sheets/s:sheet", NS)
        selected = next((item for item in sheets if item.get("name") == worksheet), None)
        if selected is None:
            raise ValueError("source_worksheet_required")
        relation_id = selected.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        relations = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        relation = next((item for item in relations if item.get("Id") == relation_id), None)
        if relation is None or relation.get("TargetMode") == "External":
            raise ValueError("source_sheet_relation_invalid")
        target = str(relation.get("Target") or "")
        target = target.lstrip("/") if target.startswith("/") else "xl/" + target
        if ".." in Path(target).parts or not target.startswith("xl/"):
            raise ValueError("source_sheet_relation_invalid")
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            shared = ["".join(item.itertext()) for item in root.findall("s:si", NS)]
        root = ElementTree.fromstring(archive.read(target))
        rows = []
        for row in root.findall("s:sheetData/s:row", NS):
            position = int(row.get("r") or len(rows) + 1)
            if position <= len(rows) or position > MAX_ROWS:
                raise ValueError("source_row_limit_exceeded")
            while len(rows) < position - 1:
                rows.append([])
            values = []
            for cell in row.findall("s:c", NS):
                index = _column_index(cell.get("r"))
                while len(values) <= index:
                    values.append("")
                raw = cell.find("s:v", NS)
                if cell.find("s:f", NS) is not None and (raw is None or raw.text is None):
                    raise ValueError("source_formula_cached_value_missing")
                if cell.get("t") == "e":
                    raise ValueError("source_formula_error")
                value = raw.text if raw is not None else ""
                if cell.get("t") == "s":
                    value = shared[int(value)]
                elif cell.get("t") == "inlineStr":
                    value = "".join(item.text or "" for item in cell.findall("s:is//s:t", NS))
                elif value and cell.get("t") not in {"str", "b"}:
                    value = float(value)
                values[index] = value if value is not None else ""
            rows.append(values)
        return rows


def read_file(params):
    from mino_scout.config import load_config
    raw = str(params.get("path") or "")
    path = Path(raw)
    if not path.is_absolute() or path.name.startswith("~$") or path.suffix.lower() not in {".csv", ".xlsx"}:
        raise ValueError("source_file_path_invalid")
    resolved = path.resolve(strict=True)
    allowed = [Path(root).expanduser().resolve(strict=True) for root in load_config().get("case_source_roots", [])]
    if not any(resolved.is_relative_to(root) for root in allowed):
        raise ValueError("source_file_root_not_authorized")
    before = resolved.stat()
    if not resolved.is_file() or before.st_size > MAX_BYTES:
        raise ValueError("source_file_size_invalid")
    with resolved.open("rb") as stream:
        content = stream.read(MAX_BYTES + 1)
    after = resolved.stat()
    if path.resolve(strict=True) != resolved or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or len(content) > MAX_BYTES:
        raise ValueError("source_file_changed_during_read")
    if path.suffix.lower() == ".xlsx":
        table = xlsx_table(content, str(params.get("worksheet") or ""))
    else:
        text = content.decode("utf-8-sig")
        table = []
        for values in csv.reader(io.StringIO(text)):
            if len(table) >= MAX_ROWS or len(values) > 256:
                raise ValueError("source_table_size_invalid")
            table.append(values)
    return {"complete": True, "table": table, "content_digest": hashlib.sha256(content).hexdigest()}


def dispatch(core, request):
    from mino_scout.schemas import EventStatus
    from mino_scout.executors.base import make_event_result, now_iso
    from mino_scout.core import _event_from_execute
    params = dict(request.params or {})
    try:
        if (params.get("contract_version") != 1 or request.scout_process_generation != core.binding_guard.process_generation
                or request.node_connection_generation != core.binding_guard.connection_generation
                or request.capability_revision != core.binding_guard.revision):
            raise ValueError("source_contract_mismatch")
        if params.get("kind") == "file":
            result = read_file(params)
        elif params.get("kind") == "sheets":
            raise ValueError("source_agent_native_required")
        elif params.get("kind") == "case_api":
            if not getattr(core, "_plugins_ready", False):
                raise ValueError("source_api_owner_unverified")
            from mino_scout.case_source_api import read_api
            result = read_api(core.node_id, params)
        else:
            raise ValueError("source_kind_invalid")
        return make_event_result(_event_from_execute(request), status=EventStatus.PASS, executor_used="core",
            started_at=now_iso(), elapsed_ms=0, summary="来源读取完成", raw_response={**result,
                **{key: params.get(key) for key in ("source_id", "read_id", "generation")}})
    except Exception as exc:
        return make_event_result(_event_from_execute(request), status=EventStatus.BLOCKED, executor_used="core",
            started_at=now_iso(), elapsed_ms=0, summary="来源读取未完成", raw_response={"complete": False,
                "reason_code": str(exc) if isinstance(exc, ValueError) and str(exc).startswith("source_") else "source_read_failed"})
