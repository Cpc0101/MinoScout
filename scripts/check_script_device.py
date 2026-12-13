#!/usr/bin/env python3
"""Disposable driver-boundary smoke with synthetic channels, images and app identities."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def exercise(runtime, base):
    from hardening_fixture import SOURCE, patch_source, prepare, record
    from mino_scout import screen
    from mino_scout.runtime.records import RecordStore
    from mino_scout.schemas import CapturedScreen

    trace = []
    repo = base / "repo"
    prepare(repo)
    core, payload, channel = record(RecordStore(base / "records"), repo)
    with patch_source(return_value={"table": [list(SOURCE.values())]}):
        case = runtime.Case(core, payload, repo, deadline=0, stop=threading.Event())
    app = case.init(case.config.sample)
    case._web_capabilities = frozenset({"keyboard_focus"})
    case._hint.update(password="not-for-device", model="fixture")
    case._recorder = SimpleNamespace(
        cancelled=lambda: False, image=lambda *a: {"artifact_id": "fixture-image"},
        append=lambda kind, row: trace.append((kind, row.get("action_seq"), row.get("capability_id"), row.get("status"))),
    )
    driver_names = {"android": "adb", "ios": "ios_wda", "web": "playwright", "mac": "mac", "win": "win"}
    core.executors = dict.fromkeys(driver_names.values(), channel)
    app._actor, app._context_id, app._page_id = "alice", "browser", "cart"
    app._web_options = {"locale": "en-US"}
    core._record_connection = threading.Event()
    core._record_connection.set()
    core._record_connection_changed = threading.Event()
    raw = {}

    def dispatched(mode, event, device, run_id, step_idx, shared):
        assert run_id == case.run_id and device.extra["run_id"] == case.run_id
        assert device.platform == case._platform and device.model == "fixture"
        assert not device.password and "password" not in device.extra
        assert device.extra["target_package"] == app._package
        assert event.seq == step_idx == case._seq and event.event_kind == event.capability_id
        name = driver_names[case._platform]
        assert event.selected_impl == {"executor": name} and event.executor_order == [name]
        assert event.params["_web_identity"] == app.identity
        if device.platform == "web":
            assert device.extra["actor"] == "alice" and device.extra["page_id"] == "cart"
            assert device.extra["web_options"] == app._web_options and device.extra["web_options"] is not app._web_options
        else:
            assert not app.identity and "web_options" not in device.extra
        assert set(shared) == {"write_stopped", "network_guard", "stdout_artifact_sink", "web_observer_sink"}
        stopped = shared["write_stopped"]
        assert not stopped()
        core._record_connection.clear()
        assert stopped()
        core._record_connection.set()
        core._record_connection_changed.set()
        assert stopped()
        core._record_connection_changed.clear()
        assert not stopped()
        case.stop.set()
        try:
            shared["network_guard"]()
        except runtime.ScriptAbort as exc:
            assert exc.status == "blocked" and exc.reason_code == "script_timeout"
        else:
            raise AssertionError("network guard ignored stop")
        finally:
            case.stop.clear()
        trace.append((mode, name, step_idx, device.adb_serial, device.udid, app.identity))
        return SimpleNamespace(status="pass", raw_response=raw, executor_used=name, summary="observed")

    def execute(event, ctx):
        assert isinstance(ctx, runtime.ExecutorContext) and ctx.selected_impl is None
        if event.capability_id == "mobile_network_read":
            assert event.seq == 0 and ctx.step_idx == -1 and ctx.shared == {} and ctx.run_id == case.run_id
            trace.append(("maintenance", event.seq, ctx.step_idx))
            return SimpleNamespace(status="pass", raw_response={"read": True})
        return dispatched("direct", event, ctx.device, ctx.run_id, ctx.step_idx, ctx.shared)

    channel.execute = execute
    for platform in driver_names:
        case._platform = platform
        core.router = None
        assert app._device("read_focused", {}).ok
        core.router = SimpleNamespace(dispatch=lambda *a, **kw: dispatched("router", *a, **kw))
        assert app._device("read_focused", {}).ok
        assert trace[-5][0] == "direct" and trace[-2][0] == "router"

    case._platform = "android"
    before = case._seq
    for reason in ("channel_missing", "declined"):
        with patch.dict(core.executors, {"adb": None if reason == "channel_missing" else channel}):
            with patch.object(channel, "supports", return_value=False):
                try:
                    app._device("read_focused", {})
                except runtime.ScriptAbort as exc:
                    assert exc.reason_code == reason and case._seq == before
                    trace.append(("rejected", reason))
                else:
                    raise AssertionError("unsupported action admitted")
    with patch.object(core.router, "dispatch", side_effect=OSError("router error")) as dispatch:
        try:
            app._device("read_focused", {})
        except OSError:
            assert dispatch.call_count == 1 and trace[-1][0] == "tool/call"
            trace.append(("router-error",))
        else:
            raise AssertionError("failed router dispatch retried on direct channel")
    before = case._seq
    assert app.network._invoke("mobile_network_read", {}) == {"read": True}
    assert case._seq == before and trace[-1][0] == "maintenance"
    assert app.hierarchy().ok
    case._platform = "web"

    def capture(device, *, timeout_sec, compress_ratio, screenshot_params):
        assert device.extra["context_id"] == "browser"
        assert (timeout_sec, compress_ratio, screenshot_params) == (15, 1.5, {"full_page": False})
        trace.append(("capture",))
        return CapturedScreen(ok=True, image_base64="QQ==", width=1, height=1)

    with patch.object(screen, "capture", capture), patch.object(screen, "cleanup", lambda shot: trace.append(("cleanup",))):
        assert app.screenshot(screenshot_params={"compress_ratio": 1.5, "fullPage": False}).ok
        assert [row[0] for row in trace[-4:]] == ["tool/call", "capture", "tool/result", "cleanup"]
        with patch.object(app, "_report", side_effect=OSError("fixture")):
            try:
                app.screenshot(full_page=False, screenshot_params={"compress_ratio": 1.5})
            except OSError:
                assert trace[-1][0] == "cleanup"
            else:
                raise AssertionError("capture reporting failure swallowed")

    case._platform = "mac"
    raw["native_capture"] = {"ok": True, "image_base64": "QQ=="}
    assert app._device("read_focused", {}).ok and app._artifact_id == "fixture-image"
    raw["native_capture"] = {"ok": False}
    try:
        app._device("read_focused", {})
    except runtime.ScriptAbort as exc:
        assert exc.reason_code == "native_capture_invalid" and exc.details["stop_run"]
        assert trace[-1][-1] == "blocked"
    else:
        raise AssertionError("invalid native capture was accepted")
    return trace


if __name__ == "__main__":
    from mino_scout.runtime import script_actions, script_contract
    assert "mino_scout.runtime.script_device" not in sys.modules
    assert "mino_scout.executors.base" not in sys.modules and "mino_scout.schemas" not in sys.modules
    from mino_scout.runtime import script_device
    from mino_scout.platform.web import component_contracts, editor_adapter, native_components
    assert "mino_scout.runtime.script_exec" not in sys.modules
    from mino_scout.runtime import script_exec as runtime
    assert runtime._frame_chain is script_contract._frame_chain
    assert runtime.ExecutorContext is script_device.ExecutorContext
    with tempfile.TemporaryDirectory(prefix="scout-device-") as tmp:
        base = Path(tmp)
        os.environ["MINO_SCOUT_DEV_HOME"] = str(base / "scout")
        trace = exercise(runtime, base)
    print(f"OK: {len(trace)} synthetic events; five platforms, direct/router, guards, maintenance and capture cleanup")
