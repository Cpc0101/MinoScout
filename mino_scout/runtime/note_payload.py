"""Bounded JSON note payloads; validation never truncates evidence."""
from __future__ import annotations

import json
import math

MAX_NOTE_BYTES = 65536
MAX_NOTE_DEPTH = 8
MAX_NOTE_MESSAGE = 500
RESERVED_FIELDS = frozenset({"name", "text", "summary", "phase", "status", "call_index",
    "op", "fields", "run_id", "session_id", "source_ref", "source_hash", "step_id"})
SECRET_FIELDS = frozenset({"password", "passwd", "pwd", "otp", "otp_code", "token",
    "secret", "secret_value", "secrets", "api_key", "apikey", "authorization",
    "access_token", "refresh_token", "id_token", "cookie", "cookies", "credential",
    "credentials", "storage_state", "session_storage", "session_key", "private_key",
    "client_secret", "install_token", "mcp_token", "image", "image_base64"})


def note_payload(message, fields):
    """Return a detached JSON copy, with credential keys explicitly redacted."""
    if not isinstance(message, str) or not isinstance(fields, dict):
        raise ValueError("note_data_invalid")
    if len(message) > MAX_NOTE_MESSAGE:
        raise ValueError("note_message_too_large")
    if any(key in RESERVED_FIELDS for key in fields):
        raise ValueError("note_reserved_field")
    budget = MAX_NOTE_BYTES

    def copy(value, depth=0):
        nonlocal budget
        if depth > MAX_NOTE_DEPTH:
            raise ValueError("note_depth_exceeded")
        budget -= 1
        if budget < 0:
            raise ValueError("note_payload_too_large")
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float and math.isfinite(value):
            return value
        if isinstance(value, str):
            try:
                budget -= len(value.encode("utf-8"))
            except UnicodeError:
                raise ValueError("note_data_invalid") from None
            if budget < 0:
                raise ValueError("note_payload_too_large")
            return value
        if isinstance(value, list):
            return [copy(item, depth + 1) for item in value]
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("note_data_invalid")
                copy(key, depth + 1)
                copied = copy(item, depth + 1)
                low = key.strip().lower()
                out[key] = "[REDACTED]" if low in SECRET_FIELDS or low.endswith(
                    ("_password", "_passwd", "_secret", "_token", "_api_key")) else copied
            return out
        raise ValueError("note_data_invalid")

    payload = {"text": copy(message), "fields": copy(fields)}
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, OverflowError, UnicodeError):
        raise ValueError("note_data_invalid") from None
    if len(encoded) > MAX_NOTE_BYTES:
        raise ValueError("note_payload_too_large")
    return payload
