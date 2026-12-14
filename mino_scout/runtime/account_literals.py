from __future__ import annotations

import io
import re
import tokenize

MARKER = "# account-literal-ok:"
EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
PASSWORD = re.compile(r"(?i)(password|passwd|pwd)\s*=\s*(['\"]).+?\2")


def _string_tokens(source: str) -> dict[int, str]:
    found: dict[int, str] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.STRING:
                found[token.start[0]] = found.get(token.start[0], "") + token.string
    except (tokenize.TokenError, IndentationError):
        for number, line in enumerate(source.splitlines(), 1):
            if not line.lstrip().startswith("#"):
                found[number] = line
    return found


def find_account_literals(source: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    raw_lines = source.splitlines()
    for number, literal in sorted(_string_tokens(source).items()):
        raw = raw_lines[number - 1] if 0 < number <= len(raw_lines) else ""
        if MARKER in raw:
            continue
        if EMAIL.search(literal):
            hits.append((number, "email"))
        elif PHONE.search(literal):
            hits.append((number, "phone"))
        elif PASSWORD.search(raw) and not raw.lstrip().startswith("#"):
            hits.append((number, "password"))
    return hits
