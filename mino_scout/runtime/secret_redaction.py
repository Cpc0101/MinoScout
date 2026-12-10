"""Sanitize copies at output boundaries; never transform execution inputs."""
from __future__ import annotations

import hmac
import os
import re
import threading
from typing import Any

_lock = threading.RLock()
_values: set[str] = set()
_ordered_values: tuple[str, ...] | None = None
_otp_key = os.urandom(32)
_otp_values: dict[bytes, None] = {}
_otp_hashes: frozenset[bytes] = frozenset()
_otp_pattern = re.compile(r"[0-9]{4,8}")
_digit_run = re.compile(r"[0-9]{4,}")
_sensitive_runs: set[str] = set()
_keys = {"password", "passwd", "secret", "secret_value", "api_key", "access_token", "authorization"}
_opaque_keys = {"credential", "storage_state", "session_storage"}


def remember(value: Any) -> None:
    global _ordered_values
    if isinstance(value, str) and value:
        from mino_scout.tools.keep_alive.log import current_run_id
        digest = hmac.digest(_otp_key, value.encode("ascii"), "sha256") if _otp_pattern.fullmatch(value) else None
        with _lock:
            if digest not in _otp_hashes and value not in _values:
                _values.add(value)
                _ordered_values = None
            _sensitive_runs.add(current_run_id.get())


def remember_otp(value: Any) -> None:
    """Keep a bounded keyed fingerprint for worker log sanitization, not the code."""
    global _otp_hashes, _ordered_values
    if not isinstance(value, str) or not _otp_pattern.fullmatch(value):
        return
    from mino_scout.tools.keep_alive.log import current_run_id
    digest = hmac.digest(_otp_key, value.encode("ascii"), "sha256")
    with _lock:
        if value in _values:
            _values.discard(value)
            _ordered_values = None
        _otp_values.pop(digest, None)
        _otp_values[digest] = None
        while len(_otp_values) > 256:
            _otp_values.pop(next(iter(_otp_values)))
        _otp_hashes = frozenset(_otp_values)
        _sensitive_runs.add(current_run_id.get())


def has_sensitive_inputs(run_id):
    with _lock:
        return run_id in _sensitive_runs


def register_inputs(params: dict) -> None:
    for key, value in params.items():
        if str(key).lower() in _keys and not isinstance(value, dict):
            remember(value)
        elif isinstance(value, dict):
            register_inputs(value)
    if params.get("sensitive") or (params.get("control") or {}).get("sensitive") or params.get("field") in {"password", "otp"} or params.get("login_field") in {"password", "otp"}:
        remember(params.get("text"))
        remember(params.get("value"))
        remember((params.get("payload") or {}).get("text"))
        remember((params.get("payload") or {}).get("value"))


def sanitize(value: Any) -> Any:
    global _ordered_values
    if isinstance(value, str):
        with _lock:
            # Reuse the immutable ordering until a new secret is registered.
            # Every string still acquires the lock and sees the latest snapshot.
            if _ordered_values is None:
                _ordered_values = tuple(sorted(_values, key=len, reverse=True))
            secrets = _ordered_values
            otps = _otp_hashes
        if otps:
            def redact_otp(match):
                digits = match[0].encode("ascii")
                if len(digits) > 128:
                    return "[REDACTED]"
                for size in range(4, min(8, len(digits)) + 1):
                    if any(hmac.digest(_otp_key, digits[i:i + size], "sha256") in otps
                           for i in range(len(digits) - size + 1)):
                        return "[REDACTED]"
                return match[0]
            value = _digit_run.sub(redact_otp, value)
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if str(k).lower() in _opaque_keys else "" if str(k).lower() in _keys and not isinstance(v, (dict, bool))
                    else sanitize(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, tuple):
        return tuple(sanitize(v) for v in value)
    return value
