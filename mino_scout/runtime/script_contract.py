"""Shared script action results, executor names, failure types and import policy."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

_EXECUTOR = {"android": "adb", "ios": "ios_wda", "web": "playwright", "mac": "mac", "win": "win"}
_BANNED = {"adbutils", "uiautomator2", "playwright", "facebook", "facebook_wda", "wda", "appium", "selenium", "subprocess"}


@dataclass(frozen=True, repr=False)
class DeviceAction:
    """One admitted action. Device resolution and stop checks stay live until dispatch."""
    capability: str
    platform: str
    run_id: str
    seq: int
    params: dict[str, Any]
    identity: dict[str, str]
    resolve_device: Callable[[], Any]
    write_stopped: Callable[[], bool]
    network_guard: Callable[[], None]
    web_observer_sink: Callable[[str, dict], None]
    stdout_artifact_sink: Callable[[str], dict | None]


def _frame_chain(frame: Any) -> list[str]:
    """frame 参数归一成 iframe 选择器链；空值表示主文档。"""
    if frame is None or frame == "":
        return []
    if isinstance(frame, (list, tuple)):
        return [str(x).strip() for x in frame if str(x).strip()]
    return [str(frame).strip()]


class ScriptHalt(BaseException):
    def __init__(self, message: str, *, reason_code: str):
        self.reason_code = reason_code
        super().__init__(message)


class ScriptAbort(Exception):
    def __init__(self, message: str, *, reason_code: str, status: str = "fail", details: dict | None = None):
        self.reason_code = reason_code
        self.status = status
        self.details = dict(details or {})
        super().__init__(message)


class ActionResult:
    def __init__(self, *, ok: bool, summary: str, status: str, data: dict[str, Any] | None = None):
        self.ok = bool(ok)
        self.summary = str(summary or "")
        self.status = str(status or "")
        self.data = dict(data or {})

    def __bool__(self) -> bool:
        return self.ok


def _build_matches(actual: str, expected: str) -> bool:
    actual, expected = actual.strip(), expected.strip()
    return bool(expected) and (actual == expected or actual.startswith(expected + " ") or actual.startswith(expected + "("))
