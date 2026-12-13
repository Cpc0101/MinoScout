"""Bind script actions to Scout drivers, without importing Case, App or the script engine."""
from __future__ import annotations

from contextlib import contextmanager
import time
from typing import Any, Callable, Iterator

from mino_scout.executors.base import DeviceRef, Executor, ExecutorContext
from mino_scout.runtime.script_contract import DeviceAction, ScriptAbort, _EXECUTOR
from mino_scout.schemas import CapturedScreen, EventResult, PlanEvent

_ITEM = {"android": "adb", "ios": "appium", "web": "chromium", "mac": "mac", "win": "win"}


class ScriptDevice:
    """The driver registry and router belong to the live core, not to the script SDK."""

    def __init__(self, core):
        self._core = core

    def require_channel(self, platform: str) -> Executor:
        executor = self._core.executors.get(_EXECUTOR.get(platform, ""))
        if executor is None:
            raise ScriptAbort(f"缺 {_ITEM.get(platform, '渠道')}", reason_code="channel_missing")
        return executor

    def dispatch(self, executor: Executor, action: DeviceAction) -> tuple[EventResult, int]:
        name = _EXECUTOR[action.platform]
        event = PlanEvent(
            seq=action.seq, capability_id=action.capability, event_kind=action.capability,
            params={**action.params, "_web_identity": action.identity},
            executor_order=[name], selected_impl={"executor": name},
        )
        started = time.perf_counter()
        router = getattr(self._core, "router", None)
        shared = {
            "write_stopped": action.write_stopped,
            "web_observer_sink": action.web_observer_sink,
            "network_guard": action.network_guard,
            "stdout_artifact_sink": action.stdout_artifact_sink,
        }
        device = action.resolve_device()
        if router is not None:
            result = router.dispatch(event, device, run_id=action.run_id, step_idx=action.seq, shared=shared)
        else:
            context = ExecutorContext(device=device, run_id=action.run_id, step_idx=action.seq, shared=shared)
            result = executor.execute(event, context)
        return result, int((time.perf_counter() - started) * 1000)

    def hierarchy(self, device: DeviceRef, *, run_id: str, hierarchy_params: dict | None):
        return self._core._hierarchy_fields(device, run_id=run_id, hierarchy_params=hierarchy_params)

    @staticmethod
    def network_maintenance(executor: Executor, resolve_device: Callable[[], DeviceRef],
                            run_id: str, capability: str, params: dict) -> EventResult:
        # SDK refresh/restore is outside script action numbering, even when the script is stopped.
        event = PlanEvent(seq=0, capability_id=capability, params=params)
        return executor.execute(event, ExecutorContext(device=resolve_device(), run_id=run_id))

    @staticmethod
    def native_capture(raw: dict) -> CapturedScreen:
        image = CapturedScreen(**raw)
        if not image.ok or not image.has_image():
            raise ValueError("missing native image")
        return image


def device_ref(*, sn: str, platform: str, hint: dict, run_id: str, package: str, url: str,
               web_resolution: str, identity: dict, web_options: dict) -> DeviceRef:
    hint = dict(hint)
    extra = {key: value for key, value in hint.items() if key not in {"password", "adb_serial", "udid", "model"}}
    extra["run_id"] = run_id
    if package:
        extra["target_package"] = package
    if url:
        extra["url"] = url
    extra["web_resolution"] = web_resolution
    if platform == "web":
        extra.update(identity)
        if web_options:
            extra["web_options"] = dict(web_options)
    serial = str(hint.get("adb_serial") or "")
    udid = str(hint.get("udid") or "")
    if platform == "android":
        from mino_scout.platform.android.script import device_serial
        serial = device_serial(sn, hint)
    elif platform == "ios":
        from mino_scout.platform.ios.script import device_udid
        udid = device_udid(sn, hint)
    return DeviceRef(sn=sn, platform=platform, adb_serial=serial, udid=udid,
                     model=str(hint.get("model") or ""), extra=extra)


@contextmanager
def capture(device: DeviceRef, ratio: float, params: dict[str, Any]) -> Iterator[CapturedScreen]:
    from mino_scout import screen

    shot = screen.capture(device, timeout_sec=15, compress_ratio=ratio, screenshot_params=params)
    try:
        yield shot
    finally:
        screen.cleanup(shot)


def validate_dialog(contract: dict[str, Any]) -> None:
    from mino_scout.platform.native.dialogs import validate
    from mino_scout.executors.desktop import DesktopUnavailable

    try:
        validate(contract)
    except DesktopUnavailable as exc:
        raise ScriptAbort(str(exc), reason_code="data_binding_invalid", status="blocked") from exc
