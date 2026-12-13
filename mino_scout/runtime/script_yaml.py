"""The script repository YAML subset shared by static checks, debug and execution."""
from __future__ import annotations

from typing import Any


def parse_yaml(text: str) -> Any:
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent_text = raw[:len(raw) - len(raw.lstrip(" "))]
        if "\t" in indent_text:
            raise ValueError("页面文件不能用 Tab 缩进")
        lines.append((len(indent_text), stripped))
    if not lines:
        return {}
    value, index = _read_block(lines, 0, lines[0][0])
    if index != len(lines):
        raise ValueError("页面文件没有解析完")
    return value


def _read_block(lines, index: int, indent: int):
    if index >= len(lines):
        return None, index
    if lines[index][0] != indent:
        raise ValueError("页面文件缩进不正确")
    if lines[index][1].startswith("- "):
        return _read_list(lines, index, indent)
    return _read_map(lines, index, indent)


def _read_map(lines, index: int, indent: int):
    body: dict[str, Any] = {}
    while index < len(lines) and lines[index][0] == indent and not lines[index][1].startswith("- "):
        key, value_text = _split_key(lines[index][1])
        index += 1
        if value_text == "":
            if index < len(lines) and lines[index][0] > indent:
                body[key], index = _read_block(lines, index, lines[index][0])
            else:
                body[key] = None
        else:
            body[key] = _flow(value_text)
    return body, index


def _read_list(lines, index: int, indent: int):
    body = []
    while index < len(lines) and lines[index][0] == indent and lines[index][1].startswith("- "):
        content = lines[index][1][2:].strip()
        index += 1
        if not content:
            if index < len(lines) and lines[index][0] > indent:
                item, index = _read_block(lines, index, lines[index][0])
            else:
                item = None
        elif content.startswith(("{", "[", '"', "'")) or ": " not in content and not content.endswith(":"):
            item = _flow(content)
        else:
            key, value_text = _split_key(content)
            child: dict[str, Any] = {}
            if value_text == "":
                if index < len(lines) and lines[index][0] > indent:
                    child[key], index = _read_block(lines, index, lines[index][0])
                else:
                    child[key] = None
            else:
                child[key] = _flow(value_text)
            child_indent = indent + 2
            while index < len(lines) and lines[index][0] == child_indent and not lines[index][1].startswith("- "):
                nested_key, nested_value = _split_key(lines[index][1])
                index += 1
                if nested_value == "":
                    if index < len(lines) and lines[index][0] > child_indent:
                        child[nested_key], index = _read_block(lines, index, lines[index][0])
                    else:
                        child[nested_key] = None
                else:
                    child[nested_key] = _flow(nested_value)
            item = child
        body.append(item)
    return body, index


def _split_key(text: str) -> tuple[str, str]:
    if text.startswith('"') or text.startswith("'"):
        value, offset = _quoted(text, 0)
        rest = text[offset:].strip()
        if not rest.startswith(":"):
            raise ValueError("页面文件的键不正确")
        return str(value), rest[1:].strip()
    key, _, rest = text.partition(":")
    return key.strip(), rest.strip()


def _flow(text: str) -> Any:
    value, offset = _flow_value(text.strip(), 0)
    if offset != len(text.strip()):
        raise ValueError("页面文件的值不正确")
    return value


def _flow_value(text: str, index: int):
    if index >= len(text):
        return None, index
    mark = text[index]
    if mark == "[":
        return _flow_list(text, index + 1)
    if mark == "{":
        return _flow_map(text, index + 1)
    if mark in {'"', "'"}:
        return _quoted(text, index)
    end = index
    while end < len(text) and text[end] not in ",}]":
        end += 1
    return _scalar(text[index:end].strip()), end


def _flow_list(text: str, index: int):
    body = []
    while index < len(text):
        index = _skip(text, index)
        if index < len(text) and text[index] == "]":
            return body, index + 1
        value, index = _flow_value(text, index)
        body.append(value)
        index = _skip(text, index)
        if index < len(text) and text[index] == ",":
            index += 1
            continue
        if index < len(text) and text[index] == "]":
            return body, index + 1
        raise ValueError("页面文件的列表不正确")
    raise ValueError("页面文件的列表没有结束")


def _flow_map(text: str, index: int):
    body: dict[str, Any] = {}
    while index < len(text):
        index = _skip(text, index)
        if index < len(text) and text[index] == "}":
            return body, index + 1
        if text[index] in {'"', "'"}:
            key, index = _quoted(text, index)
            key = str(key)
        else:
            end = index
            while end < len(text) and text[end] not in ":}":
                end += 1
            key = text[index:end].strip()
            index = end
        index = _skip(text, index)
        if index >= len(text) or text[index] != ":":
            raise ValueError("页面文件的映射不正确")
        value, index = _flow_value(text, _skip(text, index + 1))
        body[key] = value
        index = _skip(text, index)
        if index < len(text) and text[index] == ",":
            index += 1
            continue
        if index < len(text) and text[index] == "}":
            return body, index + 1
        raise ValueError("页面文件的映射不正确")
    raise ValueError("页面文件的映射没有结束")


def _quoted(text: str, index: int):
    quote = text[index]
    end = index + 1
    chars = []
    while end < len(text):
        if text[end] == "\\" and end + 1 < len(text):
            chars.append(text[end + 1])
            end += 2
            continue
        if text[end] == quote:
            return "".join(chars), end + 1
        chars.append(text[end])
        end += 1
    raise ValueError("页面文件的引号没有结束")


def _skip(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t":
        index += 1
    return index


def _scalar(text: str) -> Any:
    if text in {"true", "True"}:
        return True
    if text in {"false", "False"}:
        return False
    if text in {"null", "Null", "~", ""}:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1]
    return text
