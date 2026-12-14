from __future__ import annotations

import contextvars
import logging
import os
import threading
import sys
from datetime import datetime

current_run_id = contextvars.ContextVar("run_id", default=None)
current_step_idx = contextvars.ContextVar("step_idx", default=None)
current_flow_id = contextvars.ContextVar("flow_id", default=None)
current_node_id = contextvars.ContextVar("node_id", default=None)

RESET = "\033[0m"
RED = "\033[91m"
YELLOW = "\033[93m"
WHITE = "\033[37m"
LIGHT_WHITE = "\033[97m"

_LEVEL_COLOR = {"D": WHITE, "I": LIGHT_WHITE, "W": YELLOW, "E": RED}


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not reconfigure:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_configure_utf8_stdio()


class LogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        now = datetime.now()
        date_str = now.strftime("%m-%d %H:%M:%S.") + now.strftime("%f")[:3]
        level = record.levelname[0]
        color = _LEVEL_COLOR.get(level, RESET)
        tag = getattr(record, "tag", "default_tag")

        run_id = current_run_id.get()
        step = current_step_idx.get()
        ctx = ""
        if run_id:
            ctx = f"[{str(run_id)[:8]}"
            ctx += f"#{step}] " if step is not None else "] "

        from mino_scout.runtime.secret_redaction import sanitize
        return sanitize(
            f"{color}{date_str}  {os.getpid()}  {threading.get_ident()} "
            f"{level} {tag}: {ctx}{record.getMessage()}{RESET}"
        )


logger = logging.getLogger("MinoScout")
logger.setLevel(logging.DEBUG)
logger.propagate = False
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.addFilter(lambda record: record.levelno < logging.WARNING)
    _handler.setFormatter(LogFormatter())
    logger.addHandler(_handler)
    _errors = logging.StreamHandler(sys.stderr)
    _errors.setLevel(logging.WARNING)
    _errors.setFormatter(LogFormatter())
    logger.addHandler(_errors)

for _noisy in ("urllib3", "httpx", "websockets", "filelock", "asyncio"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)


class SLog:

    _LEVELS = {"debug": logger.debug, "info": logger.info,
               "warning": logger.warning, "error": logger.error}

    @classmethod
    def _log(cls, level: str, tag: str, message: str) -> None:
        fn = cls._LEVELS.get(level)
        if fn is not None:
            fn(message, extra={"tag": tag})

    @staticmethod
    def d(tag: str, message: str) -> None:
        SLog._log("debug", tag, message)

    @staticmethod
    def i(tag: str, message: str) -> None:
        SLog._log("info", tag, message)

    @staticmethod
    def w(tag: str, message: str) -> None:
        SLog._log("warning", tag, message)

    @staticmethod
    def e(tag: str, message: str) -> None:
        SLog._log("error", tag, message)


_SECRET_KEYS = frozenset({"password", "token", "auth_token", "session_token", "secret", "otp"})


def redact(data: dict) -> dict:
    out = {}
    for k, v in (data or {}).items():
        if k.lower() in _SECRET_KEYS and v not in (None, "", 0):
            out[k] = "***"
        elif isinstance(v, dict):
            out[k] = redact(v)
        else:
            out[k] = v
    return out
