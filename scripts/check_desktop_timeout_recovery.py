"""Offline DesktopRuntime lane, write-stop and re-observation checks."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.executors import desktop


PACKAGE = "fixture.desktop"
HOST = {"state": "probe_failed", "os": "macos", "arch": "arm64", "hostname": "fixture"}
HEALTH = {
    "schema_version": "1", "platform": "darwin", "driver_version": desktop.SDK_VERSION,
    "checks": [{"name": name, "status": "pass"} for name in ("binary_version", "platform_supported",
        "session_active", "tcc_accessibility", "tcc_screen_recording", "ax_capability")],
}


def generation(runtime, package=PACKAGE):
    state = runtime.state()
    assert state["state"] == "ready", state
    return {"session_generation": state["session_generation"], "desktop_lease": "run", "target_package": package}


def refusal(call, code, started="no"):
    try:
        call()
    except desktop.DesktopUnavailable as exc:
        receipt = exc.data["execution"]
        assert receipt["reason_code"] == code and receipt["execution_started"] == started, receipt
        if started == "unknown":
            assert exc.data["execution_control"]["stop_run"] is True
        return exc
    raise AssertionError(f"Expected {code}")


def settle(runtime):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with runtime._lock:
            if runtime._active_call is None:
                return
        time.sleep(.005)
    raise AssertionError("Native call did not settle")


def read_capture(runtime, hint, run, _ratio):
    runtime._check(hint, run)
    return {"capture_id": "fresh-observation", "session_generation": hint["session_generation"]}


def check_probe_timeout(pool):
    runtime = desktop.DesktopRuntime()
    entered, release = threading.Event(), threading.Event()
    probes = []

    def health():
        probes.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        return HEALTH

    try:
        with patch.object(runtime, "_health", return_value=HEALTH):
            before = generation(runtime)
        runtime._observations["old"] = {"stale": True}
        with patch.object(runtime, "_health", side_effect=health), patch.object(desktop, "_HEALTH_TIMEOUT", .12):
            future = pool.submit(runtime.state)
            assert entered.wait(3)
            timed_out = future.result(3)
            assert timed_out["state"] == "probe_failed" and timed_out["session_generation"] != before["session_generation"]
            assert not runtime._observations
            for _ in range(4):
                assert runtime.state()["state"] == "probe_failed"
                refusal(lambda: runtime.observe(before, "run"), "desktop_lane_draining")
            assert len(probes) == 1, "a probe overtook an unfinished native call"
            release.set()
            settle(runtime)
            after = generation(runtime)
            assert after["session_generation"] not in (before["session_generation"], timed_out["session_generation"])
            assert len(probes) == 2 and probes[0] == probes[1], "recovery changed Cua worker"
            assert runtime._observe_before_write is None
    finally:
        release.set()
        runtime.shutdown()


def check_completed_timeout():
    runtime = desktop.DesktopRuntime()
    try:
        with patch.object(runtime, "_health", side_effect=TimeoutError("native call returned a timeout")):
            state = runtime.state()
            assert state["state"] == "probe_failed"
            assert runtime._active_call is None, "returned timeout should not leave a draining lane"
        with patch.object(runtime, "_health", return_value=HEALTH), patch.object(
                runtime, "_action", side_effect=TimeoutError("native write returned a timeout")):
            hint = generation(runtime)
            refusal(lambda: runtime.action("launch_app", {}, hint, "run"), "desktop_write_timeout", "unknown")
            after = generation(runtime)
            assert after["session_generation"] != hint["session_generation"]
            refusal(lambda: runtime.action("launch_app", {}, after, "run"), "desktop_observation_required")
    finally:
        runtime.shutdown()


def check_write_timeout(pool, *, upstream):
    runtime = desktop.DesktopRuntime()
    runtime._loop = asyncio.new_event_loop()
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    calls = []

    async def native_click():
        calls.append("native")
        entered.set()
        assert release.wait(5)
        return "late success"

    def action(_cap, params, hint, run_id, *_guard):
        runtime._check(hint, run_id, mutate=True)
        if params.get("slow"):
            runtime._await(native_click())
            calls.append("late follow-up")
        else:
            calls.append("explicit new action")
        return {"execution": {"execution_started": "yes"}}

    try:
        with (
            patch.object(runtime, "_health", return_value=HEALTH),
            patch.object(runtime, "_action", side_effect=action),
            patch.object(runtime, "_observe", side_effect=lambda *args: read_capture(runtime, *args)),
            patch.object(desktop, "_ACTION_TIMEOUT", 3 if upstream else .12),
        ):
            before = generation(runtime)
            code = "desktop_write_stopped" if upstream else "desktop_write_timeout"
            future = pool.submit(refusal, lambda: runtime.action("tap_xy", {"slow": True}, before, "run",
                                                                 write_stopped=stopped.is_set), code, "unknown")
            assert entered.wait(3)
            assert runtime.state()["state"] == "ready"  # Healthy action should not queue a probe.
            refusal(lambda: runtime.action("tap_xy", {}, before, "run"), "desktop_lane_busy")
            if upstream:
                stopped.set()
                assert not future.done()
            else:
                unknown = future.result(3)
            assert runtime.state()["state"] == "probe_failed"
            refusal(lambda: runtime.observe(before, "run"), "desktop_lane_draining")
            assert calls == ["native"]
            release.set()
            if upstream:
                unknown = future.result(3)
            settle(runtime)
            after = generation(runtime)
            assert after["session_generation"] != before["session_generation"]
            refusal(lambda: runtime.action("tap_xy", {}, after, "run"), "desktop_observation_required")
            try:
                runtime.observe(before, "run")
            except desktop.DesktopUnavailable:
                pass
            else:
                raise AssertionError("stale generation recovered a write")
            runtime.observe({**after, "target_package": "fixture.other"}, "run")
            refusal(lambda: runtime.action("tap_xy", {}, after, "run"), "desktop_observation_required")
            runtime.observe(after, "run")
            refusal(lambda: runtime.action("tap_xy", {}, after, "run", write_stopped=lambda: True),
                    "desktop_write_stopped")
            assert calls == ["native"], "late result or observation replayed the original action"
            runtime.action("tap_xy", {}, after, "run")
            assert calls == ["native", "explicit new action"]
            assert unknown.data["execution"]["execution_started"] == "unknown"
    finally:
        release.set()
        runtime.shutdown()


def check_native_dialog_unknown():
    from PIL import Image

    runtime = desktop.DesktopRuntime()
    runtime._loop = asyncio.new_event_loop()
    image_io = io.BytesIO()
    Image.new("RGB", (4, 4)).save(image_io, format="PNG")
    image = SimpleNamespace(data_base64=base64.b64encode(image_io.getvalue()).decode(), mime_type="image/png")
    app = SimpleNamespace(running=True, active=True, pid=10, bundle_id=PACKAGE, launch_path="")
    window = {"pid": 10, "window_id": 20, "title": "Fixture", "is_on_screen": True}
    identity = {"pid": 10, "window_id": 20, "capture_id": "capture", "snapshot_id": "snapshot"}
    calls = []

    class Driver:
        async def list_apps(self, _):
            return SimpleNamespace(apps=[app])

        async def list_windows(self, _):
            return SimpleNamespace(windows=[window])

        async def call_tool(self, name, _):
            assert name == "get_window_state"
            data = {**identity, "screenshot_width": 4, "screenshot_height": 4, "elements_complete": True,
                    "elements": [{"label": "Fixture text"}, {"label": "Continue", "role": "AXButton",
                                                           "enabled": True, "element_token": "fixture"}]}
            return SimpleNamespace(is_error=False, degraded=False, images=[image], structured_json=json.dumps(data))

        async def click(self, _):
            calls.append("dialog click")
            return SimpleNamespace(is_error=True)

    sdk = SimpleNamespace(ListAppsInput=lambda: None, ListWindowsInput=dict, ClickInput=dict,
                          ActionTarget=SimpleNamespace(WINDOW=dict), ClickPosition=SimpleNamespace(ELEMENT=str),
                          InputDeliveryMode=SimpleNamespace(FOREGROUND="foreground"))
    try:
        with patch.object(runtime, "_health", return_value=HEALTH), patch.object(runtime, "_session", return_value=(sdk, Driver())):
            hint = generation(runtime)
            params = {"native_dialog": {"owner_package": PACKAGE, "window_title": "Fixture",
                                        "button_label": "Continue", "button_role": "AXButton",
                                        "expected_texts": ["Fixture text"]}}
            refusal(lambda: runtime.action("tap_element", params, hint, "run"), "native_write_outcome_unknown", "unknown")
            after = generation(runtime)
            refusal(lambda: runtime.action("tap_element", params, after, "run"), "desktop_observation_required")
            assert calls == ["dialog click"]
            assert runtime.action("get_foreground_app", {}, after, "run")["target_active"] is True
            assert runtime._observe_before_write is None and calls == ["dialog click"]
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    with (
        ThreadPoolExecutor(1) as pool,
        patch.object(desktop, "host_session", side_effect=lambda: dict(HOST)),
        patch.object(desktop.importlib.metadata, "version", return_value=desktop.SDK_VERSION),
    ):
        check_probe_timeout(pool)
        check_completed_timeout()
        check_write_timeout(pool, upstream=False)
        check_write_timeout(pool, upstream=True)
        check_native_dialog_unknown()
    print("OK: native lane drain, no probe backlog, fresh desk generation, unknown write and dialog recovery")
