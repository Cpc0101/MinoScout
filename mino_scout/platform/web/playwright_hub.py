# !/usr/bin/env python
# -*-coding:utf-8 -*-
"""进程内 Playwright 会话：和 adb 一样由 MiniOrangeServer 调起，Chromium 是子进程。

Playwright 的 sync API 必须在创建它的线程里用。CaseRunner 每个 sn 一条 worker
线程，因此 Hub 按线程保存 Playwright / Browser，按 sn 保存当前 Context/Page。
"""
from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import stat
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
import time
import traceback
from pathlib import Path
from typing import Any, Optional

from mino_scout.platform.web.playwright_observability import (
    WebObservability,
    apply_context_options,
    context_kwargs,
    validate_context_options,
)
from mino_scout.platform.web.viewports import (
    DEFAULT_WEB_RESOLUTION,
    normalize_web_resolution,
    web_viewport,
)
from mino_scout.platform.web.web_url import normalize_goto_url, validate_page_url
from mino_scout.tools.keep_alive.log import SLog

TAG = "PlaywrightHub"

# Backward-compatible globals now describe the configured default viewport.
_DEFAULT_VIEWPORT = web_viewport(DEFAULT_WEB_RESOLUTION)
VIEWPORT_W = int(_DEFAULT_VIEWPORT["width"])
VIEWPORT_H = int(_DEFAULT_VIEWPORT["height"])


@dataclass(frozen=True)
class _ProbeReceipt:
    generation: tuple
    path: Path | None = None
    executable: tuple | None = None
    retry_at: float = 0.0


_probe_lock = threading.Condition()
_probe_cache: _ProbeReceipt | None = None
_probe_inflight = False
_PROBE_FAILURE_TTL_SEC = 5.0
_MAX_CACHED_BROWSERS_PER_OWNER = 2
_MAX_CONTEXTS_PER_OWNER = 32


def browsers_dir() -> Path:
    if getattr(sys,"frozen",False): return Path(sys.executable).resolve().parent / "ms-playwright"
    from mino_scout.config import config_dir
    return config_dir() / "bin" / "ms-playwright"


def apply_browsers_path() -> Path:
    """Point Playwright at the onedir copy (or Studio-installed) Chromium."""
    existing = str(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if existing:
        return Path(existing)
    dest = browsers_dir()
    try:
        if dest.is_dir() and any(dest.iterdir()):
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(dest)
            return dest
    except OSError:
        pass
    return dest


def web_slot_sn(scout_id: str) -> str:
    """Per-node Playwright sn: `web` + alphanumeric scout_id. Fixed for that install."""
    sid = "".join(c for c in str(scout_id or "").lower() if c.isalnum())
    if not sid: raise ValueError("web_node_identity_required")
    return f"web{sid}"


def is_web_slot(sn: str = "", platform: str = "") -> bool:
    s = str(sn or "")
    valid = s.startswith("web") and len(s)>3 and s[3:].isascii() and s[3:].isalnum() and s==s.lower()
    return valid and (not platform or platform=="web")


_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def normalize_web_identity(
    actor: str = "default",
    context_id: str = "",
    page_id: str = "",
) -> tuple[str, str, str]:
    """Validate the optional actor/context/page identity used by multi-account runs.

    Calling the browser API without an explicit identity keeps the legacy
    ``sn::run_id`` session key.  Scripts that use ``case.init(actor=...)`` get a
    stable, deterministic identity tuple instead.
    """
    values = [str(actor or "").strip(), str(context_id or "").strip(), str(page_id or "").strip()]
    if not any(values):
        return "", "", ""
    actor_v = values[0] or "default"
    for name, value in (("actor", actor_v), ("context_id", values[1] or actor_v), ("page_id", values[2] or "main")):
        if not _IDENTITY_RE.fullmatch(value):
            raise ValueError(f"web_identity_invalid:{name}")
    return actor_v, values[1] or actor_v, values[2] or "main"


def _session_key(
    sn: str,
    run_id: str = "",
    *,
    actor: str = "",
    context_id: str = "",
    page_id: str = "",
) -> str:
    base = str(sn or "").strip() or "web"
    rid = str(run_id or "").strip()
    legacy = f"{base}::{rid}" if rid else base
    actor_v, context_v, _page_v = normalize_web_identity(actor, context_id, page_id)
    if not actor_v:
        return legacy
    # A page selects an active tab; it does not own another BrowserContext.
    # All tabs for one actor/context lease share cookies and storage.
    return f"{legacy}::actor={actor_v}::context={context_v}"


def _browser_key(sn: str, resolution: str = DEFAULT_WEB_RESOLUTION) -> str:
    """同一 Web 设备的不同分辨率不能复用带固定 window-size 的浏览器。"""
    return f"{_session_key(sn)}::{normalize_web_resolution(resolution)}"


def looks_like_url(value: str) -> bool:
    return bool(normalize_goto_url(value))


_GOTO_WAIT_STATES = frozenset({"commit", "domcontentloaded", "load", "networkidle"})


def goto_options_from_params(params: dict[str, Any] | None) -> tuple[str, int]:
    p = dict(params or {})
    wait_until = str(p.get("wait_until") or p.get("load_state") or "domcontentloaded").strip().lower()
    if wait_until not in _GOTO_WAIT_STATES:
        raise ValueError("web_goto_wait_invalid")
    raw_timeout = p.get("timeout_ms", p.get("goto_timeout_ms", 60_000))
    if type(raw_timeout) is not int or not 5_000 <= raw_timeout <= 120_000:
        raise ValueError("web_goto_timeout_invalid")
    return wait_until, raw_timeout


def goto_url(page: Any, url: str, *, params: dict[str, Any] | None = None) -> None:
    wait_until, timeout = goto_options_from_params(params)
    target = validate_page_url(url)
    page.goto(target, wait_until=wait_until, timeout=timeout)


def pick_goto_url(*candidates: Any) -> str:
    for raw in candidates:
        url = normalize_goto_url("" if raw is None else str(raw))
        if url:
            return url
    return ""


def headed_from_env() -> bool:
    """仅 probe / 无 EXECUTE 时的本机缺省。跑用例时 headed 由 Nexus device_hint 决定。"""
    raw = str(os.environ.get("MINIORANGE_PLAYWRIGHT_HEADED", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def headed_from_hint(hint: dict | None, *, default_headed: bool = False) -> bool:
    """读 EXECUTE.device_hint：headless=true → 无头；headed=false → 无头。缺省无头。"""
    extra = hint if isinstance(hint, dict) else {}
    if "headless" in extra:
        return not bool(extra.get("headless"))
    if "headed" in extra:
        return bool(extra.get("headed"))
    return default_headed


# probe_playwright() 的"可用"状态名。上游用 "available" 而不是 "connected" ——
# 语义是"包和 Chromium 都在"，不是"此刻正驱动着浏览器"。
# 导成常量，避免调用方各写一遍字面量再写错（已经踩过一次）。
PROBE_OK_STATE = "available"

_QUIET_INSTALLED = False


def is_playwright_closed_noise(message: str, *, extra: str = "", exc_name: str = "") -> bool:
    """Playwright 关 page/browser 时 asyncio 会甩 TargetClosedError，不是业务故障。"""
    if exc_name == "TargetClosedError":
        return True
    text = f"{message} {extra}"
    if "TargetClosedError" in text or "Target page, context or browser has been closed" in text:
        return True
    if "Task was destroyed but it is pending" in message and (
        "playwright" in extra or "Connection.run" in extra
    ):
        return True
    return False


def is_playwright_closed_exception(exc: Exception) -> bool:
    """Whether a close operation failed only because the target was already gone."""
    return is_playwright_closed_noise(
        str(exc), extra=repr(exc), exc_name=type(exc).__name__
    )


class _PlaywrightClosedFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        extra_parts: list[str] = []
        if record.args:
            extra_parts.append(str(record.args))
        if record.exc_text:
            extra_parts.append(record.exc_text)
        exc_name = ""
        if record.exc_info and record.exc_info[1] is not None:
            extra_parts.append(repr(record.exc_info[1]))
            extra_parts.append("".join(traceback.format_exception(*record.exc_info)))
            exc_name = type(record.exc_info[1]).__name__
        extra = " ".join(extra_parts)
        return not is_playwright_closed_noise(record.getMessage(), extra=extra, exc_name=exc_name)


def install_playwright_closed_quiet() -> None:
    """进程级只滤 Playwright 关连接的噪音，不影响 transport 的 ConnectionClosedError。"""
    global _QUIET_INSTALLED
    if _QUIET_INSTALLED:
        return
    _QUIET_INSTALLED = True
    logging.getLogger("asyncio").addFilter(_PlaywrightClosedFilter())


class _ProbeUnavailable(Exception):
    pass


def _stamp(path: Path, *, required=False, executable=False):
    try:
        info = path.stat()
        if required and (not stat.S_ISREG(info.st_mode) or info.st_size <= 0
                         or not os.access(path, os.R_OK | (os.X_OK if executable and os.name != "nt" else 0))):
            raise OSError("unusable runtime file")
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        if required:
            raise
        return None


def _playwright_env(name):
    # These selectors can also be supplied by Playwright's npm environment.
    for key in (name, f"npm_config_{name.lower()}", f"npm_package_config_{name.lower()}"):
        if key in os.environ:
            return os.environ[key]
    return ""


def _probe_generation() -> tuple:
    """Fingerprint the installed launch inputs without loading or starting Playwright."""
    apply_browsers_path()
    spec = importlib.util.find_spec("playwright")
    if spec is None or not spec.origin:
        raise _ProbeUnavailable("未安装 playwright：pip install playwright && playwright install chromium")
    package = Path(spec.origin).parent
    driver = package / "driver"
    bundle = driver / "package"
    override = os.environ.get("PLAYWRIGHT_NODEJS_PATH")
    if override is None:
        node = driver / ("node.exe" if sys.platform == "win32" else "node")
    else:
        resolved = shutil.which(override)
        if resolved is None:
            raise _ProbeUnavailable("Playwright Node 启动器缺失或不可执行")
        node = Path(resolved)
    browser_selection = _playwright_env("PLAYWRIGHT_BROWSERS_PATH")
    relative_base = ""
    if browser_selection and browser_selection != "0" and not Path(browser_selection).is_absolute():
        relative_base = _playwright_env("INIT_CWD") or os.getcwd()
    launcher = Path(sys.executable)
    try:
        # Only the public executable_path property resolves a browser. These
        # pinned-release artifacts are used solely to invalidate that result.
        return (
            package, launcher, _stamp(launcher, required=True, executable=True),
            _stamp(launcher.parent / "runtime.lock"),
            _stamp(Path(spec.origin)), node, _stamp(node, required=True, executable=True),
            _stamp(bundle / "cli.js", required=True),
            _stamp(bundle / "package.json", required=True),
            _stamp(bundle / "browsers.json", required=True),
            _stamp(bundle / "lib" / "server" / "registry" / "index.js"),
            browser_selection, relative_base,
            _playwright_env("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE"),
            tuple(os.environ.get(key) for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_CACHE_HOME", "NODE_OPTIONS")),
        )
    except OSError:
        raise _ProbeUnavailable("Playwright 本机启动文件缺失或不可读") from None


def _browser_stamp(path: Path):
    try:
        return _stamp(path, required=True, executable=True)
    except OSError:
        return None


def _resolve_chromium_path() -> Path:
    from playwright.sync_api import sync_playwright

    owner = sync_playwright().start()
    try:
        value = owner.chromium.executable_path
        path = Path(value)
        if not value or not path.is_absolute():
            raise ValueError("invalid executable path")
        return path
    finally:
        owner.stop()


def _probe_result(receipt: _ProbeReceipt) -> tuple[str, dict]:
    if receipt.executable is not None:
        return PROBE_OK_STATE, {"browser": "chromium", "path": str(receipt.path), "headed": headed_from_env()}
    if receipt.path is not None:
        return "disconnected", {"reason": "Chromium 可执行文件缺失或不可执行"}
    return "disconnected", {"reason": "Playwright 无法解析 Chromium 可执行文件"}


def probe_playwright() -> tuple[str, dict]:
    """Resolve once per launch generation and stat the executable on every probe."""
    global _probe_cache, _probe_inflight
    install_playwright_closed_quiet()
    try:
        generation = _probe_generation()
    except _ProbeUnavailable as exc:
        return "disconnected", {"reason": str(exc)}
    except (OSError, ValueError, ImportError):
        return "disconnected", {"reason": "Playwright 本机路径无法验证"}

    with _probe_lock:
        old = _probe_cache
        if old is not None and old.generation == generation:
            if old.path is not None:
                stamp = _browser_stamp(old.path)
                if stamp == old.executable or old.executable is None:
                    # The path remains authoritative even if browser install
                    # completes after a miss. No driver is needed to re-stat it.
                    _probe_cache = _ProbeReceipt(generation, old.path, stamp)
                    return _probe_result(_probe_cache)
            elif time.monotonic() < old.retry_at:
                return _probe_result(old)
        if _probe_inflight:
            if (_probe_lock.wait_for(lambda: not _probe_inflight, timeout=1.0)
                    and _probe_cache is not None and _probe_cache.generation == generation):
                return _probe_result(_probe_cache)
            return "disconnected", {"reason": "Playwright 正在刷新本机路径"}
        _probe_inflight = True

    receipt = None
    try:
        try:
            path = _resolve_chromium_path()
            stamp = _browser_stamp(path)
        except Exception:
            path, stamp = None, None
        try:
            unchanged = generation == _probe_generation()
        except (_ProbeUnavailable, OSError, ValueError, ImportError):
            unchanged = False
        if not unchanged:
            return "disconnected", {"reason": "Playwright 安装路径已变更，等待重新验证"}
        receipt = _ProbeReceipt(generation, path, stamp,
                                retry_at=time.monotonic() + _PROBE_FAILURE_TTL_SEC if path is None else 0.0)
        return _probe_result(receipt)
    finally:
        with _probe_lock:
            if receipt is not None:
                _probe_cache = receipt
            _probe_inflight = False
            _probe_lock.notify_all()


class _LaneGeneration:
    pass


class PlaywrightHub:
    def __init__(self) -> None:
        install_playwright_closed_quiet()
        self._local = threading.local()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        from weakref import WeakValueDictionary
        # Live lanes/sessions hold their generation. Retired IDs need no tombstones.
        self._run_tokens: WeakValueDictionary[str, _LaneGeneration] = WeakValueDictionary()
        # key_down is intentionally cross-event state.  It belongs to the
        # actor/context lease and is released before that context is closed.
        self._pressed_keys: dict[str, set[str]] = {}
        self._pressed_key_owners: dict[str, int] = {}
        # Serialize state checks together with Playwright keyboard/page actions.
        # Each entry is retained until the last concurrent user exits so an
        # operation can never hold a detached lock object.
        self._session_guards: dict[str, dict[str, Any]] = {}
        # Timeout retirement happens off the owning Playwright thread. Keep
        # those page/context handles and held keys for closure on the owning
        # thread instead of dropping evidence or touching Playwright cross-thread.
        self._retired_sessions: list[dict[str, Any]] = []

    def _retain_session_guard(self, session: str) -> dict[str, Any]:
        with self._lock:
            state = self._session_guards.get(session)
            if state is None:
                state = {"lock": threading.RLock(), "users": 0}
                self._session_guards[session] = state
            state["users"] = int(state.get("users") or 0) + 1
            return state

    def _drop_session_guard(self, session: str, state: dict[str, Any]) -> None:
        with self._lock:
            state["users"] = max(0, int(state.get("users") or 0) - 1)
            if state["users"]:
                return
            if session in self._sessions or session in self._pressed_keys:
                return
            if self._session_guards.get(session) is state:
                self._session_guards.pop(session, None)

    @contextmanager
    def _session_guard(self, session: str):
        state = self._retain_session_guard(session)
        lock = state["lock"]
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            self._drop_session_guard(session, state)

    @staticmethod
    def _held_keys(row: dict[str, Any]) -> set[str]:
        return {str(key) for key in (row.get("_held_keys") or set()) if str(key)}

    def _retire_rows_locked(self, rows: list[tuple[str, dict[str, Any] | None]]) -> None:
        """Move invalidated sessions off the active table without losing cleanup.

        This method never invokes Playwright and therefore may run on the timeout
        coordinator. The owning Playwright thread releases retained keys while
        closing the row in shutdown_thread().
        """
        for session, row in rows:
            held = set(self._pressed_keys.pop(session, set()) or set())
            owner = int(self._pressed_key_owners.pop(session, 0) or 0)
            if not row and not held:
                continue
            retired = dict(row or {})
            retired["_session_key"] = session
            retired["_held_keys"] = held
            retired["owner_thread"] = int(retired.get("owner_thread") or owner)
            self._retired_sessions.append(retired)

    def _playwright(self):
        pw = getattr(self._local, "pw", None)
        if pw is None:
            from playwright.sync_api import sync_playwright

            install_playwright_closed_quiet()
            pw = sync_playwright().start()
            self._quiet_thread_loop()
            self._local.pw = pw
            self._local.browsers = {}
            SLog.i(TAG, f"playwright started thread={threading.get_ident()}")
        return pw

    @staticmethod
    def _quiet_thread_loop() -> None:
        """能挂到正在跑的 loop 就挂；挂不到就靠 asyncio logger filter。"""
        import asyncio

        def handler(loop, context):
            exc = context.get("exception")
            name = type(exc).__name__ if exc is not None else ""
            msg = str(context.get("message") or "")
            extra = f"{msg} {exc!r}"
            if is_playwright_closed_noise(msg, extra=extra, exc_name=name):
                return
            loop.default_exception_handler(context)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.set_exception_handler(handler)

    def _browser_pinned(self, browser) -> bool:
        owner = threading.get_ident()
        with self._lock:
            return any(row.get("owner_thread") == owner and (row.get("browser") is None or row["browser"] is browser)
                       for row in [*self._sessions.values(), *self._retired_sessions])

    @staticmethod
    def _close_cached_browser(browser) -> bool:
        try:
            if browser.is_connected():
                browser.close()
            return not browser.is_connected()
        except Exception as exc:
            return is_playwright_closed_exception(exc)

    def _browser(
        self,
        sn: str,
        *,
        headed: Optional[bool] = None,
        web_resolution: str = DEFAULT_WEB_RESOLUTION,
    ):
        resolution = normalize_web_resolution(web_resolution)
        viewport = web_viewport(resolution)
        key = _browser_key(sn, resolution)
        head = headed_from_env() if headed is None else bool(headed)
        browsers: dict = getattr(self._local, "browsers", {})
        modes: dict = getattr(self._local, "browser_headed", {})
        uncertain = getattr(self._local, "uncertain_browsers", set())
        if getattr(self._local, "launch_uncertain", False) or key in uncertain:
            raise RuntimeError("browser_cleanup_unconfirmed")
        browser = browsers.get(key)
        if browser is not None:
            if modes.get(key) == head:
                try:
                    if browser.is_connected():
                        browsers.pop(key)
                        browsers[key] = browser
                        return browser
                except Exception:
                    pass
            if self._browser_pinned(browser) or not self._close_cached_browser(browser):
                raise RuntimeError("browser_close_unconfirmed")
            browsers.pop(key, None)
            modes.pop(key, None)
        if len(browsers) >= _MAX_CACHED_BROWSERS_PER_OWNER:
            for old_key, old in list(browsers.items()):
                if old_key in uncertain or self._browser_pinned(old) or not self._close_cached_browser(old):
                    continue
                browsers.pop(old_key, None)
                modes.pop(old_key, None)
                break
            else:
                raise RuntimeError("web_browser_cache_capacity")
        pw = self._playwright()
        launch_args = ["--disable-dev-shm-usage", "--force-device-scale-factor=1"]
        if head:
            launch_args.extend([f"--window-size={viewport['width']},{viewport['height']}", "--window-position=80,40"])
        try:
            browser = pw.chromium.launch(headless=not head, args=launch_args)
        except BaseException:
            self._local.launch_uncertain = True
            raise
        browsers[key] = browser
        modes[key] = head
        self._local.browsers = browsers
        self._local.browser_headed = modes
        SLog.i(TAG, f"chromium launched sn={key} headed={head}")
        return browser

    def _close_unpublished_context(self, browser, context, page, observability, *, key, sn, run_id) -> None:
        try:
            context.close()
        except BaseException as exc:
            if not (isinstance(exc, Exception) and is_playwright_closed_exception(exc)):
                # Preserve the handle until its owner proves context or process
                # teardown. This row pins the browser against size-cache eviction.
                with self._lock:
                    self._retired_sessions.append({
                        "context": context, "page": page, "browser": browser, "observability": observability,
                        "owner_thread": threading.get_ident(), "sn": sn, "run_id": run_id, "_session_key": key,
                    })
            if not isinstance(exc, Exception):
                raise

    def open_case(
        self,
        sn: str,
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
        base_url: str = "",
        headed: Optional[bool] = None,
        goto_params: dict[str, Any] | None = None,
        web_resolution: str = DEFAULT_WEB_RESOLUTION,
        credential: dict[str, Any] | None = None,
        web_options: dict[str, Any] | None = None,
        evidence_sink=None,
    ) -> Any:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        resolution = normalize_web_resolution(web_resolution)
        viewport = web_viewport(resolution)
        web_options = validate_context_options(web_options)
        # A fresh context replaces only this actor/context. Other actors in the
        # same run stay alive and retain their independent authentication.
        if not self.close_case(sn, run_id=run_id, actor=actor_v, context_id=context_v, page_id=page_v):
            raise RuntimeError("browser_context_close_unconfirmed")
        browser_key = _browser_key(sn, resolution)
        if getattr(self._local, "uncertain_browsers", None):
            raise RuntimeError("browser_cleanup_unconfirmed")
        owner = threading.get_ident()
        with self._lock:
            if any(row.get("owner_thread") == owner and row.get("_session_key") == key for row in self._retired_sessions):
                raise RuntimeError("browser_context_close_unconfirmed")
            count = sum(row.get("owner_thread") == owner for row in self._sessions.values())
            count += sum(row.get("owner_thread") == owner for row in self._retired_sessions)
            if count >= _MAX_CONTEXTS_PER_OWNER:
                raise RuntimeError("web_context_cache_capacity")
        browser = self._browser(_session_key(sn), headed=headed, web_resolution=resolution)
        browser_context_options = context_kwargs(web_options)
        try:
            context = browser.new_context(
                viewport=viewport,
                screen=viewport,
                device_scale_factor=1,
                ignore_https_errors=True,
                **browser_context_options,
                **({"storage_state": credential["storage_state"]} if credential else {}),
            )
        except BaseException:
            # The backend may have created a context before its reply was lost.
            self._local.uncertain_browsers = getattr(self._local, "uncertain_browsers", set()) | {browser_key}
            raise
        page = observability = None
        try:
            page = context.new_page()
            # Clock and listeners must exist before authentication injection or
            # the first application request, otherwise early evidence is lost.
            apply_context_options(context, page, web_options)
            observability = WebObservability(
                page,
                {"actor": actor_v or "default", "context_id": context_v or "default", "page_id": page_v or "main"},
                dict(web_options or {}),
                evidence_sink=evidence_sink,
            )
            url = normalize_goto_url(base_url)
            if credential and credential.get("session_storage"):
                # Chromium script exists only for the first navigation. Later logout,
                # refresh and token rotation must not resurrect the saved baseline.
                import json
                cdp = context.new_cdp_session(page)
                script = "const saved = " + json.dumps(credential["session_storage"], ensure_ascii=True) + ";" + \
                    "if (saved[location.origin]) { for (const [k,v] of Object.entries(saved[location.origin])) sessionStorage.setItem(k,v); }"
                identifier = cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": "(() => {" + script + "})()"})["identifier"]
                try:
                    if url:
                        goto_url(page, url, params=goto_params)
                finally:
                    try:
                        cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier})
                    finally:
                        cdp.detach()
            elif url:
                goto_url(page, url, params=goto_params)
        except BaseException as exc:
            try:
                if observability is not None:
                    observability.record_navigation_error(exc, base_url)
            finally:
                self._close_unpublished_context(browser, context, page, observability, key=key, sn=sn, run_id=run_id)
            if credential and isinstance(exc, Exception):
                raise RuntimeError("web_auth_restore_failed") from None
            raise
        published = self._publish_session(
            key,
            {
                "context": context,
                "page": page,
                "browser": browser,
                "base_url": url,
                "web_resolution": resolution,
                "sn": str(sn or ""),
                "run_id": str(run_id or ""),
                "actor": actor_v,
                "context_id": context_v,
                "page_id": page_v,
                "web_options": dict(web_options or {}),
                "observability": observability,
            },
            run_id=str(run_id or ""),
        )
        if not published:
            # The lane may expire while navigation/auth restoration is in flight.
            # This result is not owned by any session, so close it on the thread
            # that created it instead of returning a page that can never be found.
            self._close_unpublished_context(browser, context, page, observability, key=key, sn=sn, run_id=run_id)
            raise RuntimeError("web_lane_expired")
        SLog.i(TAG, f"case context ready sn={key} resolution={resolution} url={url or 'about:blank'}")
        return page

    def note_lane(self, run_id: str) -> None:
        """本线程开始执行这条 run 时记下代次。超时换线程后再记一次新的。"""
        rid = str(run_id or "")
        with self._lock:
            token = self._run_tokens.get(rid)
            if token is None:
                self._run_tokens[rid] = token = _LaneGeneration()
        self._local.lane_run = rid
        self._local.lane_token = token

    def retire_lane(self, run_id: str) -> None:
        """这条 run 的页面作废。旧线程稍后回来也不能把页面写回去。"""
        self._bump_runs([str(run_id or "")])

    def retire_owner(self, owner: int) -> None:
        """Invalidate every page generation opened by a timed-out worker."""
        ident = int(owner or 0)
        if not ident:
            return
        with self._lock:
            run_ids = []
            rows: list[tuple[str, dict[str, Any] | None]] = []
            for key, row in list(self._sessions.items()):
                if int(row.get("owner_thread") or 0) != ident:
                    continue
                run_ids.append(str(row.get("run_id") or ""))
                rows.append((key, self._sessions.pop(key, None)))
            self._retire_rows_locked(rows)
        self._bump_runs(run_ids)

    def _bump_runs(self, run_ids: list[str]) -> None:
        with self._lock:
            for rid in run_ids:
                rid = str(rid or "")
                if rid:
                    self._run_tokens.pop(rid, None)
                else:
                    self._run_tokens.clear()
                if not rid:
                    rows = [(key, self._sessions.pop(key, None))
                            for key in list(self._sessions)]
                    self._retire_rows_locked(rows)
                    for key in list(self._pressed_keys):
                        if key not in self._sessions:
                            self._retire_rows_locked([(key, None)])
                    continue
                rows = [(key, self._sessions.pop(key, None))
                        for key, row in list(self._sessions.items())
                        if str(row.get("run_id") or "") == rid]
                self._retire_rows_locked(rows)

    def release_this_lane(self) -> bool:
        """只关本线程启动的浏览器。别的线程上的页面不动。"""
        return self.shutdown_thread()

    def _lane_open(self, run_id: str) -> bool:
        rid = str(run_id or "")
        local_run = str(getattr(self._local, "lane_run", "") or "")
        local_token = getattr(self._local, "lane_token", None)
        if local_token is None or local_run != rid:
            return True
        with self._lock:
            return self._run_tokens.get(rid, 0) == local_token

    def _replace_page(self, key: str, page: Any, *, run_id: str) -> bool:
        if not self._lane_open(run_id):
            SLog.w(TAG, f"丢弃过期 Tab 写入 sn={key}")
            return False
        token = getattr(self._local, "lane_token", 0)
        with self._lock:
            row = self._sessions.get(key)
            if not row or row.get("lane_token", 0) != token:
                SLog.w(TAG, f"丢弃无主 Tab 写入 sn={key}")
                return False
            if row.get("focus_proof") and row.get("owner_thread") != threading.get_ident():
                return False
            record = row.pop("focus_proof", None)
            row["page"] = page
            row["owner_thread"] = threading.get_ident()
        self._dispose_focus(record)
        return True

    def _publish_session(self, key: str, row: dict[str, Any], *, run_id: str) -> bool:
        rid = str(run_id or "")
        if not self._lane_open(rid):
            SLog.w(TAG, f"丢弃过期页面写入 sn={key}")
            return False
        row["owner_thread"] = threading.get_ident()
        row["lane_token"] = getattr(self._local, "lane_token", 0)
        with self._lock:
            if self._run_tokens.get(rid, 0) != row["lane_token"]:
                SLog.w(TAG, f"丢弃过期页面写入 sn={key}")
                return False
            self._sessions[key] = row
            return True

    @staticmethod
    def _focus_session(key):
        sn, run_id, actor, context_id, page_id = key
        return _session_key(sn, run_id, actor=actor, context_id=context_id, page_id=page_id)

    @staticmethod
    def _dispose_focus(record) -> None:
        if record is None:
            return
        for _, _, document in record[2]:
            try:
                document.dispose()
            except Exception:
                # The context/page may already have closed.
                pass

    def remember_focus(self, key, page, documents) -> bool:
        """Hold at most one focus proof per currently owned context."""
        session = self._focus_session(key)
        with self._lock:
            row = self._sessions.get(session)
            if (row is None or row.get("page") is not page
                    or row.get("owner_thread") != threading.get_ident()):
                return False
            record = row.get("focus_proof")
            row["focus_proof"] = (key, page, documents)
        self._dispose_focus(record)
        return True

    def forget_focus(self, key) -> None:
        session = self._focus_session(key)
        with self._lock:
            row = self._sessions.get(session)
            if row is None or row.get("owner_thread") != threading.get_ident():
                return
            record = row.pop("focus_proof", None)
        self._dispose_focus(record)

    def focus_proof(self, key):
        session = self._focus_session(key)
        with self._lock:
            row = self._sessions.get(session)
            if row is None or row.get("owner_thread") != threading.get_ident():
                return None
            record = row.get("focus_proof")
            if record is None or record[0] != key:
                return None
            return record[1], tuple(record[2])

    def current_page(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> Any:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        rid = str(run_id or "")
        with self._lock:
            row = dict(self._sessions.get(key) or {})
            token = self._run_tokens.get(rid, 0)
        if not row:
            return None
        if "lane_token" in row and row.get("lane_token", 0) != token:
            return None
        return row.get("page")

    def keyboard_down(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        key: str,
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> None:
        """Press and retain one key for the actor/context lease."""
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        session = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._session_guard(session):
            with self._lock:
                row = dict(self._sessions.get(session) or {})
                held = set(self._pressed_keys.get(session) or set())
            page = row.get("page")
            if page is None:
                raise RuntimeError("web_session_missing")
            if key in held:
                raise RuntimeError("web_key_already_down")
            # Record before the Playwright call so a timeout retirement racing a
            # blocked key_down still knows which key must be released on cleanup.
            with self._lock:
                self._pressed_keys.setdefault(session, set()).add(key)
                self._pressed_key_owners[session] = threading.get_ident()
            try:
                page.keyboard.down(key)
            except BaseException:
                with self._lock:
                    values = self._pressed_keys.get(session)
                    if values is not None:
                        values.discard(key)
                        if not values:
                            self._pressed_keys.pop(session, None)
                            self._pressed_key_owners.pop(session, None)
                raise

    def keyboard_up(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        key: str,
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> None:
        """Release a key that this lease explicitly pressed."""
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        session = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._session_guard(session):
            with self._lock:
                row = dict(self._sessions.get(session) or {})
                held = set(self._pressed_keys.get(session) or set())
            if key not in held:
                raise RuntimeError("web_key_not_down")
            page = row.get("page")
            if page is None:
                raise RuntimeError("web_session_missing")
            page.keyboard.up(key)
            with self._lock:
                values = self._pressed_keys.get(session)
                if values is not None:
                    values.discard(key)
                    if not values:
                        self._pressed_keys.pop(session, None)
                        self._pressed_key_owners.pop(session, None)

    def release_pressed_keys(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> list[str]:
        """Best-effort release for every key held by this actor/context lease."""
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        session = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._session_guard(session):
            with self._lock:
                keys = set(self._pressed_keys.get(session, set()) or set())
                row = dict(self._sessions.get(session) or {})
            failures = self._release_key_set(row.get("page"), keys)
            released = keys - set(failures)
            if released:
                with self._lock:
                    values = self._pressed_keys.get(session)
                    if values is not None:
                        values.difference_update(released)
                        if not values:
                            self._pressed_keys.pop(session, None)
                            self._pressed_key_owners.pop(session, None)
            return failures

    @staticmethod
    def _release_key_set(page: Any, keys: set[str]) -> list[str]:
        failures: list[str] = []
        if page is None:
            return sorted(keys)
        for key in sorted(keys):
            try:
                page.keyboard.up(key)
            except Exception as exc:
                if is_playwright_closed_exception(exc):
                    continue
                failures.append(key)
        return failures

    def current_observability(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> WebObservability | None:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._lock:
            row = self._sessions.get(key) or {}
        obs = row.get("observability")
        page = row.get("page")
        if obs is not None and page is not None:
            obs.attach_page(page)
            obs.page = page
        return obs

    def current_url(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> str:
        page = self.current_page(
            sn,
            run_id=run_id,
            actor=actor,
            context_id=context_id,
            page_id=page_id,
        )
        if page is None:
            return ""
        try:
            return str(page.url or "")
        except Exception:
            return ""

    def _clip_from_params(self, params: dict[str, Any] | None) -> dict[str, float] | None:
        p = dict(params or {})
        clip = p.get("clip")
        if isinstance(clip, dict) and all(k in clip for k in ("x", "y", "width", "height")):
            return {
                "x": float(clip["x"]),
                "y": float(clip["y"]),
                "width": float(clip["width"]),
                "height": float(clip["height"]),
            }
        region = p.get("region")
        if isinstance(region, (list, tuple)) and len(region) >= 4:
            x1, y1, x2, y2 = [float(region[i]) for i in range(4)]
            return {"x": x1, "y": y1, "width": max(1.0, x2 - x1), "height": max(1.0, y2 - y1)}
        return None

    def screenshot_png(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        timeout_ms: int = 8_000,
        base_url: str = "",
        headed: Optional[bool] = None,
        screenshot_params: dict[str, Any] | None = None,
        web_resolution: str = DEFAULT_WEB_RESOLUTION,
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> bytes:
        page = self.current_page(
            sn,
            run_id=run_id,
            actor=actor,
            context_id=context_id,
            page_id=page_id,
        )
        if page is None:
            page = self.open_case(
                sn,
                run_id=run_id,
                actor=actor,
                context_id=context_id,
                page_id=page_id,
                base_url=base_url,
                headed=headed,
                web_resolution=web_resolution,
            )
        if page is None:
            raise RuntimeError("playwright 当前没有打开的页面")
        try:
            page.wait_for_load_state("domcontentloaded", timeout=500)
        except Exception:
            pass
        p = dict(screenshot_params or {})
        cap_ms = max(2000, min(int(p.get("timeout_ms") or timeout_ms or 8_000), 30_000))
        # Web 默认截取完整文档；显式 full_page=False 可退化为当前视口。
        full_page = bool(p["full_page"] if "full_page" in p else p.get("fullPage", True))
        clip = self._clip_from_params(p)
        kwargs: dict[str, Any] = {
            "type": "png",
            "full_page": full_page,
            "scale": "css",
            "animations": "disabled",
            "caret": "hide",
            "timeout": cap_ms,
        }
        from mino_scout.runtime.secret_redaction import has_sensitive_inputs
        kwargs["mask"] = [page.locator('input[type="password"]')]
        if has_sensitive_inputs(run_id):
            kwargs["mask"].append(page.locator('input, textarea, [contenteditable="true"]'))
        if clip and not full_page:
            kwargs["clip"] = clip
        return page.screenshot(**kwargs)

    def list_tabs(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> list[dict[str, Any]]:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._lock:
            row = self._sessions.get(key) or {}
        ctx = row.get("context")
        active = row.get("page")
        if ctx is None:
            return []
        out: list[dict[str, Any]] = []
        try:
            pages = list(ctx.pages)
        except Exception:
            pages = [active] if active else []
        for i, pg in enumerate(pages):
            if pg is None:
                continue
            try:
                out.append(
                    {
                        "index": i,
                        "url": str(pg.url or ""),
                        "title": str(pg.title() or ""),
                        "active": pg is active,
                    }
                )
            except Exception:
                out.append({"index": i, "url": "", "title": "", "active": pg is active})
        return out

    def switch_tab(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        tab_index: int | None = None,
        target_page: Any = None,
        url_contains: str = "",
        title_contains: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> Any:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._session_guard(key):
            with self._lock:
                row = self._sessions.get(key) or {}
            ctx = row.get("context")
            if ctx is None:
                raise RuntimeError("无浏览器上下文")
            pages = list(ctx.pages)
            target = target_page if target_page in pages and not target_page.is_closed() else None
            if target_page is not None and target is None:
                raise RuntimeError("目标 Page 不属于当前有效上下文")
            if target_page is None and tab_index is not None:
                idx = int(tab_index)
                if 0 <= idx < len(pages):
                    target = pages[idx]
            needle_url = str(url_contains or "").strip()
            needle_title = str(title_contains or "").strip()
            if target is None and (needle_url or needle_title):
                for pg in pages:
                    try:
                        if needle_url and needle_url not in str(pg.url or ""):
                            continue
                        if needle_title and needle_title not in str(pg.title() or ""):
                            continue
                        target = pg
                        break
                    except Exception:
                        continue
            if target is None:
                raise RuntimeError("未找到目标 Tab")
            # Keyboard state is page-scoped in Playwright. Keep the same
            # session guard from release through publishing the new page.
            self.release_pressed_keys(
                sn, run_id=run_id, actor=actor_v, context_id=context_v, page_id=page_v
            )
            try:
                target.bring_to_front()
            except Exception:
                pass
            if not self._replace_page(key, target, run_id=str(run_id or "")):
                try:
                    ctx.close()
                except Exception:
                    pass
                raise RuntimeError("web_lane_expired")
            self.current_observability(
                sn, run_id=run_id, actor=actor_v, context_id=context_v, page_id=page_v
            )
            return target

    def open_tab(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        url: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> Any:
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        with self._session_guard(key):
            with self._lock:
                row = self._sessions.get(key) or {}
            ctx = row.get("context")
            if ctx is None:
                raise RuntimeError("无浏览器上下文")
            self.release_pressed_keys(
                sn, run_id=run_id, actor=actor_v, context_id=context_v, page_id=page_v
            )
            raw_dest = str(url or "").strip()
            dest = normalize_goto_url(raw_dest)
            if raw_dest and not dest:
                raise ValueError("web_uri_invalid")
            page = ctx.new_page()
            try:
                if dest:
                    goto_url(page, dest)
            except BaseException:
                try:
                    page.close()
                except Exception:
                    pass
                raise
            if not self._replace_page(key, page, run_id=str(run_id or "")):
                try:
                    ctx.close()
                except Exception:
                    pass
                raise RuntimeError("web_lane_expired")
            self.current_observability(
                sn, run_id=run_id, actor=actor_v, context_id=context_v, page_id=page_v
            )
            return page

    def a11y_text(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        max_chars: int = 4000,
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> str:
        page = self.current_page(
            sn,
            run_id=run_id,
            actor=actor,
            context_id=context_id,
            page_id=page_id,
        )
        if page is None:
            return ""
        try:
            snap = page.locator("body").aria_snapshot()
        except Exception:
            try:
                snap = page.inner_text("body")
            except Exception as exc:
                return f"(a11y 失败: {exc})"
        text = str(snap or "").strip()
        if len(text) > max_chars:
            return text[:max_chars]
        return text

    def _session_keys_for_sn(self, sn: str) -> list[str]:
        prefix = _session_key(sn) + "::"
        bare = _session_key(sn)
        with self._lock:
            keys = list(self._sessions.keys())
        out = [k for k in keys if k == bare or k.startswith(prefix)]
        return out

    def _close_session_row(self, session: str, row: dict[str, Any] | None) -> bool:
        if not row:
            with self._lock:
                # A key set without a row is incomplete cleanup evidence; retain
                # it so a later owner-thread shutdown can report it truthfully.
                held = set(self._pressed_keys.get(session) or set())
            return not held
        page = row.get("page")
        ctx = row.get("context")
        obs = row.get("observability")
        with self._lock:
            held = set(self._pressed_keys.pop(session, set()) or set())
            self._pressed_key_owners.pop(session, None)
        failures = held
        closed = False
        try:
            failures = self._release_key_set(page, held)
            row_closed = not failures
            if obs is not None:
                try:
                    obs.flush_summary()
                except Exception as exc:
                    if not is_playwright_closed_exception(exc):
                        row_closed = False
            for obj in (page, ctx):
                if obj is None:
                    continue
                try:
                    obj.close()
                except Exception as exc:
                    if not is_playwright_closed_exception(exc):
                        row_closed = False
            closed = row_closed
        finally:
            if not closed:
                row["_session_key"] = session
                row["_held_keys"] = failures
                with self._lock:
                    self._retired_sessions.append(row)
            elif row.get("owner_thread") == threading.get_ident():
                self._dispose_focus(row.pop("focus_proof", None))
        return closed

    def _close_keys(self, keys: list[str]) -> bool:
        closed = True
        for session in dict.fromkeys(keys):
            with self._session_guard(session):
                with self._lock:
                    row = self._sessions.pop(session, None)
                closed = self._close_session_row(session, row) and closed
        return closed

    def _close_retired_sessions(self, owner: int | None = None) -> bool:
        with self._lock:
            selected = []
            retained = []
            for row in self._retired_sessions:
                if owner is not None and int(row.get("owner_thread") or 0) != int(owner):
                    retained.append(row)
                else:
                    selected.append(row)
            self._retired_sessions = retained
        closed = True
        for row in selected:
            session = str(row.get("_session_key") or "")
            held = self._held_keys(row)
            failures = self._release_key_set(row.get("page"), held)
            row_closed = not failures
            obs = row.get("observability")
            if obs is not None:
                try:
                    obs.flush_summary()
                except Exception as exc:
                    if not is_playwright_closed_exception(exc):
                        row_closed = False
            for obj in (row.get("page"), row.get("context")):
                if obj is None:
                    continue
                try:
                    obj.close()
                except Exception as exc:
                    if not is_playwright_closed_exception(exc):
                        row_closed = False
            if not row_closed:
                # There is no usable page generation to retry through normal
                # calls; retain the row for shutdown diagnostics until the
                # browser process itself is confirmed closed.
                row["_held_keys"] = failures
                with self._lock:
                    self._retired_sessions.append(row)
            elif row.get("owner_thread") == threading.get_ident():
                self._dispose_focus(row.pop("focus_proof", None))
            closed = row_closed and closed
            if session:
                with self._lock:
                    self._pressed_keys.pop(session, None)
                    self._pressed_key_owners.pop(session, None)
        return closed

    def close_case(
        self,
        sn: str = "",
        *,
        run_id: str = "",
        actor: str = "",
        context_id: str = "",
        page_id: str = "",
    ) -> bool:
        """Close exactly one actor/context/page session."""
        actor_v, context_v, page_v = normalize_web_identity(actor, context_id, page_id)
        key = _session_key(sn, run_id, actor=actor_v, context_id=context_v, page_id=page_v)
        return self._close_keys([key])

    def close_run(self, sn: str, run_id: str = "", *, shutdown_browser: bool = False) -> None:
        """Close every actor/context/page of this application and run."""
        rid = str(run_id or "")
        with self._lock:
            keys = [key for key, row in self._sessions.items()
                    if str(row.get("sn") or "") == str(sn or "")
                    and str(row.get("run_id") or "") == rid]
        self._close_keys(keys)
        if not shutdown_browser:
            return
        if self._session_keys_for_sn(sn):
            return
        sn_key = _session_key(sn)
        uncertain = getattr(self._local, "uncertain_browsers", set())
        browsers: dict = getattr(self._local, "browsers", None) or {}
        modes: dict = getattr(self._local, "browser_headed", None) or {}
        self._local.browsers = browsers
        self._local.browser_headed = modes
        keys = [k for k in browsers if k == sn_key or k.startswith(sn_key + "::")]
        for key in keys:
            browser = browsers.get(key)
            if browser is None or key in uncertain or self._browser_pinned(browser):
                continue
            try:
                browser.close()
            except Exception as exc:
                if not is_playwright_closed_exception(exc):
                    # Retain the handle for final shutdown/review; losing it would
                    # make a later cleanup falsely report that no browser remains.
                    continue
            try:
                if not browser.is_connected():
                    browsers.pop(key, None)
                    modes.pop(key, None)
            except Exception as exc:
                if is_playwright_closed_exception(exc):
                    browsers.pop(key, None)
                    modes.pop(key, None)
                else:
                    # Retain ordinary failures for final shutdown/review; losing
                    # the handle would hide a browser that is still alive.
                    continue

    def release_run(self, run_id: str) -> bool:
        """任务 cancel / 结束：关闭该 run_id 下所有会话并返回关闭回执。"""
        rid = str(run_id or "").strip()
        if not rid:
            return True
        with self._lock:
            keys = [key for key, row in self._sessions.items()
                    if str(row.get("run_id") or "") == rid]
        return self._close_keys(keys)

    def shutdown_thread(self) -> bool:
        closed = True
        owner = threading.get_ident()
        with self._lock:
            keys = [key for key, row in self._sessions.items()
                    if int(row.get("owner_thread") or 0) == owner]
        closed = self._close_keys(keys) and closed
        closed = self._close_retired_sessions(owner) and closed
        browsers: dict = getattr(self._local, "browsers", None) or {}
        pw = getattr(self._local, "pw", None)
        had_resources = bool(browsers or pw is not None)
        remaining = {}
        for sn, browser in list(browsers.items()):
            try:
                if browser.is_connected():
                    browser.close()
                if browser.is_connected():
                    remaining[sn] = browser
                    closed = False
            except Exception as exc:
                if not is_playwright_closed_exception(exc):
                    remaining[sn] = browser
                    closed = False
        self._local.browsers = remaining
        self._local.browser_headed = {key: value for key, value in
            (getattr(self._local, "browser_headed", None) or {}).items() if key in remaining}
        playwright_closed = True
        if pw is not None:
            try:
                pw.stop()
                self._local.pw = None
            except Exception as exc:
                if is_playwright_closed_exception(exc):
                    self._local.pw = None
                else:
                    playwright_closed = False
                    closed = False
            SLog.i(TAG, f"playwright stopped thread={threading.get_ident()}")
        if had_resources and not remaining and playwright_closed:
            self._local.uncertain_browsers = set()
            self._local.launch_uncertain = False
            # page/context/flush errors are progressive diagnostics. Once the
            # owning browser and Playwright instance are confirmed gone, their
            # retained rows no longer describe a live resource.
            with self._lock:
                self._retired_sessions = [
                    row for row in self._retired_sessions
                    if int(row.get("owner_thread") or 0) != int(owner)
                ]
            return True
        return closed


_HUB: Optional[PlaywrightHub] = None
_HUB_LOCK = threading.Lock()


def get_hub() -> PlaywrightHub:
    global _HUB
    with _HUB_LOCK:
        if _HUB is None:
            _HUB = PlaywrightHub()
        return _HUB
