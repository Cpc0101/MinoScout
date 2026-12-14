# -*-coding:utf-8 -*-
from __future__ import annotations

import re
import shlex
import time
from typing import Any, Callable, Optional

from mino_scout.tools.keep_alive.log import SLog

TAG = "LowLevel"

_CMD_WHITELIST = frozenset({
    "input", "dumpsys", "am", "pm", "settings", "getprop", "svc", "cmd",
    "locksettings", "appops", "logcat", "pidof", "wm", "content", "monkey",
    "echo", "cat", "grep", "sleep",
})

_DANGER_PATTERNS = (
    re.compile(r"(^|\s)rm(\s|$)"),
    re.compile(r"(^|\s)dd(\s|$)"),
    re.compile(r"(^|\s)reboot(\s|$)"),
    re.compile(r"(^|\s)mount(\s|$)"),
    re.compile(r"(^|\s)su(\s|$)"),
    re.compile(r"[>;`$]"),
    re.compile(r"\|\s*sh\b"),
    re.compile(r"\|\s*sh$"),
    re.compile(r"&&|\|\|"),
)

_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:/@%,+=\- ]*$")

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class LowLevelError(Exception):
    pass


def render_template(template: str, params: dict[str, Any]) -> str:
    missing: list[str] = []
    bad: list[str] = []

    def _sub(m: re.Match) -> str:
        key = m.group(1)
        if key not in params or params[key] is None:
            missing.append(key)
            return ""
        val = str(params[key])
        if not _SAFE_VALUE_RE.match(val):
            bad.append(f"{key}={val!r}")
            return ""
        return val

    out = _PLACEHOLDER_RE.sub(_sub, template or "")
    if missing:
        raise LowLevelError(f"low_level 模板缺少参数: {sorted(set(missing))}")
    if bad:
        raise LowLevelError(f"low_level 参数含非法字符: {bad}")
    return out.strip()


def assert_command_allowed(cmd: str) -> None:
    text = (cmd or "").strip()
    if not text:
        raise LowLevelError("low_level 命令为空")
    for pat in _DANGER_PATTERNS:
        if pat.search(text):
            raise LowLevelError(f"low_level 命令含危险片段（{pat.pattern}）: {text}")
    try:
        head = shlex.split(text)[0]
    except ValueError as exc:
        raise LowLevelError(f"low_level 命令无法解析: {exc}") from exc
    if head not in _CMD_WHITELIST:
        raise LowLevelError(
            f"low_level 命令首词 {head!r} 不在白名单内；"
            f"如确需支持请在 low_level._CMD_WHITELIST 显式添加"
        )


def _parse_raw(text: str) -> Any:
    return text


def _parse_lines(text: str) -> Any:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _parse_keyvalue_lines(text: str) -> Any:
    out: dict[str, str] = {}
    for ln in _parse_lines(text):
        for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_.]*)\s*[=:]\s*([^\s,]+)", ln):
            out.setdefault(m.group(1), m.group(2))
    return out


def _parse_first_token(text: str) -> Any:
    lines = _parse_lines(text)
    if not lines:
        return ""
    parts = lines[0].split()
    return parts[0] if parts else ""


_PARSERS: dict[str, Callable[[str], Any]] = {
    "": _parse_raw,
    "raw": _parse_raw,
    "lines": _parse_lines,
    "keyvalue_lines": _parse_keyvalue_lines,
    "first_token": _parse_first_token,
}


def parse_output(text: str, parser: str) -> Any:
    fn = _PARSERS.get((parser or "").strip().lower())
    if fn is None:
        raise LowLevelError(
            f"未知 parse={parser!r}；可用：{sorted(k for k in _PARSERS if k)}"
        )
    return fn(text)


class LowLevelOutcome:

    def __init__(self, *, read_only=False, receipt_source="low_level.shell.v1") -> None:
        self.read_only = read_only
        self.receipt_source = receipt_source
        self.dispatched = 0
        self.completed = 0
        self.uncertain = False
        self.ok: bool = True
        self.summary: str = ""
        self.error: str = ""
        self.data: dict[str, Any] = {}
        self.commands: list[dict[str, Any]] = []

    def as_raw_response(self) -> dict[str, Any]:
        boundary = ("no" if self.read_only or not self.dispatched or not self.completed and not self.uncertain
                    else "unknown" if self.uncertain else "yes")
        phase = "completed" if self.ok else "resolve" if boundary == "no" else "action"
        return {"low_level": self.data, "cmds": self.commands,
                "execution": {"execution_started": boundary, "phase": phase, "source": self.receipt_source}}


ShellRunner = Callable[[str], tuple[int, str, str]]


def run_low_level(
    low: dict[str, Any],
    params: dict[str, Any],
    shell: ShellRunner,
    *,
    log_prefix: str = "",
    read_only: bool = False,
    receipt_source: str = "low_level.shell.v1",
) -> LowLevelOutcome:
    out = LowLevelOutcome(read_only=read_only, receipt_source=receipt_source)
    kind = str((low or {}).get("kind") or "").strip().lower()
    if not kind:
        kind = "shell" if low.get("shell") else ""
    try:
        if kind == "shell":
            _run_single(low, params, shell, out)
        elif kind == "shell_batch":
            _run_batch(low, params, shell, out)
        elif kind == "shell_seq":
            _run_seq(low, params, shell, out)
        else:
            raise LowLevelError(
                f"不支持的 low_level.kind={kind!r}；可用：shell / shell_batch / shell_seq"
            )
    except LowLevelError as exc:
        out.ok = False
        out.error = str(exc)
        out.summary = "low_level 声明被拒绝"
        SLog.w(TAG, f"{log_prefix}rejected: {exc}")
    except Exception:
        out.ok = False
        out.error = "low_level_runner_error"
        out.summary = "低层动作执行异常，保留实际调用边界"
    return out


def _exec_one(cmd: str, shell: ShellRunner, out: LowLevelOutcome) -> tuple[int, str, str]:
    assert_command_allowed(cmd)
    out.dispatched += 1
    started = time.perf_counter()
    rc = None
    try:
        rc, stdout, stderr = shell(cmd)
    except Exception:
        out.uncertain = True
        raise
    finally:
        elapsed = (time.perf_counter() - started) * 1000
        if elapsed >= 250:
            try:
                SLog.i(TAG, f"PERF command_index={out.dispatched} executable={shlex.split(cmd)[0]} "
                            f"elapsed_ms={elapsed:.2f} rc={rc}")
            except Exception:
                pass
    if rc == 0:
        out.completed += 1
    elif rc != -2:
        out.uncertain = True
    out.commands.append({"cmd": cmd, "rc": rc})
    return rc, stdout, stderr


def _allowed_rcs(item: dict, default: tuple[int, ...] = (0,)) -> tuple[int, ...]:
    raw = item.get("allow_rc")
    if raw is None:
        return default
    if isinstance(raw, (int, str)):
        raw = [raw]
    try:
        return tuple(int(x) for x in raw)
    except (TypeError, ValueError) as exc:
        raise LowLevelError(f"allow_rc 必须是整数或整数列表，得到 {raw!r}") from exc


def _run_single(low: dict, params: dict, shell: ShellRunner, out: LowLevelOutcome) -> None:
    cmd = render_template(str(low.get("shell") or ""), params)
    rc, stdout, stderr = _exec_one(cmd, shell, out)
    parsed = parse_output(stdout, str(low.get("parse") or ""))
    out.data["result"] = parsed
    if rc in _allowed_rcs(low):
        out.summary = str(low.get("summary") or f"执行 {cmd[:60]}")
    else:
        out.ok = False
        out.error = (stderr or stdout or f"rc={rc}")[:240]
        out.summary = f"命令失败 rc={rc}"


def _run_batch(low: dict, params: dict, shell: ShellRunner, out: LowLevelOutcome) -> None:
    commands = low.get("commands") or []
    if not isinstance(commands, list) or not commands:
        raise LowLevelError("low_level.kind=shell_batch 需要非空 commands 列表")
    parser = str(low.get("parse") or "")
    batch_allow = low.get("allow_rc")
    okc = 0
    for item in commands:
        if not isinstance(item, dict):
            raise LowLevelError(f"commands 每项必须是 dict，得到 {type(item).__name__}")
        name = str(item.get("name") or "").strip()
        if not name:
            raise LowLevelError("commands 每项必须有 name")
        cmd = render_template(str(item.get("shell") or ""), params)
        try:
            rc, stdout, stderr = _exec_one(cmd, shell, out)
        except LowLevelError as exc:
            out.data[name] = {"error": str(exc)}
            continue
        if item.get("allow_rc") is not None:
            allowed = _allowed_rcs(item)
        elif batch_allow is not None:
            allowed = _allowed_rcs({"allow_rc": batch_allow})
        else:
            allowed = (0,)
        if rc in allowed:
            out.data[name] = parse_output(stdout, str(item.get("parse") or parser))
            okc += 1
        else:
            out.data[name] = {"error": (stderr or stdout or f"rc={rc}")[:200]}
    out.ok = okc > 0 if out.read_only else okc == len(commands)
    out.summary = f"采集 {okc}/{len(commands)} 项"
    if not out.ok:
        out.error = "全部采集项均失败"


def _run_seq(low: dict, params: dict, shell: ShellRunner, out: LowLevelOutcome) -> None:
    steps = low.get("steps") or []
    if not isinstance(steps, list) or not steps:
        raise LowLevelError("low_level.kind=shell_seq 需要非空 steps 列表")
    for idx, item in enumerate(steps, 1):
        if not isinstance(item, dict):
            raise LowLevelError(f"steps 每项必须是 dict，得到 {type(item).__name__}")
        cmd = render_template(str(item.get("shell") or ""), params)
        rc, stdout, stderr = _exec_one(cmd, shell, out)
        expect_rc = item.get("expect_rc", 0)
        if expect_rc is not None and rc != int(expect_rc):
            out.ok = False
            out.error = (stderr or stdout or f"rc={rc}")[:240]
            out.summary = f"第 {idx}/{len(steps)} 步失败：{cmd[:50]}"
            return
        if item.get("name"):
            out.data[str(item["name"])] = parse_output(stdout, str(item.get("parse") or ""))
    out.summary = str(low.get("summary") or f"顺序执行 {len(steps)} 步完成")
