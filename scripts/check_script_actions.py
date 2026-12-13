#!/usr/bin/env python3
"""Exercise the action → evidence → assertion boundary without a device or server."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def exercise(runtime, base):
    from hardening_fixture import SOURCE, patch_source, prepare, record
    from mino_scout.runtime.records import RecordStore

    store = RecordStore(base / "records")
    repo = base / "repo"
    prepare(repo)
    trace = []

    def setup(*, fail_record="", router=False):
        core, payload, channel = record(store, repo)
        with patch_source(return_value={"table": [list(SOURCE.values())]}):
            case = runtime.Case(core, payload, repo, deadline=0, stop=threading.Event())
        app = case.init(case.config.sample)

        def append(kind, row):
            trace.append((kind, row.get("action_seq"), row.get("capability_id"), row.get("status"),
                          row.get("params"), row.get("checker")))
            if fail_record == kind:
                raise OSError("fixture record failed")

        def execute(event, *args, **kwargs):
            cap = event.capability_id
            trace.append(("route" if router else "execute", event.seq, cap))
            assert event.executor_order == ["adb"] and event.selected_impl == {"executor": "adb"}
            assert "_business_control" not in event.params
            status, raw = "pass", {"known": True, "value": {"field": ["original"]}}
            if cap == "input":
                raw = {"execution": {"execution_started": "yes"}, "password": "hidden"}
            if cap == "check_focused":
                status, raw = "fail", {"focused": False}
            if cap == "tap":
                status, raw = "blocked", {"execution": {"execution_started": "unknown",
                    "reason_code": "write_outcome_unknown"},
                    "execution_control": {"stop_run": True, "resource_isolated": True}}
            if cap == "network_expect_wait":
                status, raw = "blocked", {"reason_code": "cancelled"}
            return SimpleNamespace(status=status, raw_response=raw, executor_used="adb", summary=cap)

        case._recorder = SimpleNamespace(append=append, cancelled=lambda: False)
        if router:
            core.router = SimpleNamespace(dispatch=execute)
        else:
            channel.execute = execute
        return case, app

    def reject(call, reason, error=runtime.ScriptAbort):
        try:
            call()
        except error as exc:
            assert exc.reason_code == reason, (exc.reason_code, reason)
            trace.append(("raised", reason))
            return exc
        raise AssertionError("expected " + reason)

    case, app = setup(router=True)
    result = app._device("read_focused", {})
    result.data["value"]["field"][0] = "mutated"
    signal = case.nexus.observed(result, "value.field.0")
    case.nexus.assert_equal(signal, "original")
    assert trace[:4] == [
        ("tool/call", 1, "read_focused", None, {}, None), ("route", 1, "read_focused"),
        ("tool/result", 1, "read_focused", "pass", None, None),
        ("assertion/result", None, None, "pass", None, "equal"),
    ]
    fake = runtime.ActionResult(ok=True, status="pass", summary="copy", data=signal.data)
    reject(lambda: case.nexus.assert_equal(fake, "original"), "observation_required")
    action = app._device("input", {"text": "private", "credential": "hidden", "_business_control": "page.entry"})
    assert "password" not in action.data
    assert case._successful_actions[-1]["control"] == "page.entry"
    assert trace[-3][4] == {"text_length": 7, "credential_configured": True, "_business_control": "page.entry"}
    reject(lambda: case.nexus.assert_equal(signal, "original"), "observation_stale")

    case, app = setup()
    focused = app._device("check_focused", {}, allow_failed=True)
    case.nexus.assert_equal(case.nexus.observed(focused, "focused"), False)
    assert not case._latched_error
    exc = reject(lambda: app._device("tap", {}), "write_outcome_unknown")
    assert exc.details["resource_isolated"] is True and trace[-2][0] == "tool/result"
    latched = case._latched_error
    assert reject(lambda: app._device("input", {}), "write_outcome_unknown") is latched
    assert trace[-2][0] == "raised"

    case, app = setup(fail_record="tool/result")
    exc = reject(lambda: app._device("input", {}), "action_report_failed")
    assert exc is case._latched_error and exc.details["execution_started"] == "yes"
    assert trace[-3][0] == "execute" and trace[-2][0] == "tool/result"
    case, app = setup(fail_record="tool/result")
    exc = reject(lambda: app._device("tap", {}), "write_outcome_unknown")
    assert exc is case._latched_error and exc.details["resource_isolated"] is True
    assert isinstance(exc.__cause__, OSError)
    case, app = setup(fail_record="tool/call")
    try:
        app._device("input", {})
    except OSError:
        assert trace[-1][0] == "tool/call" and not case.touched
    else:
        raise AssertionError("unrecorded write executed")

    case, app = setup()
    result = app._device("read_focused", {})
    signal = case.nexus.observed(result, "value.field.0")
    exc = reject(lambda: case.nexus.assert_equal(signal, "different"), "assertion_failed")
    assert exc is case._latched_error and trace[-2][0] == "assertion/result" and trace[-2][3] == "fail"
    assert reject(lambda: app._device("input", {}), "assertion_failed") is exc
    assert trace[-2][0] == "raised"

    case, app = setup()
    reject(lambda: app._device("network_expect_wait", {}), "cancelled", runtime.ScriptHalt)
    assert trace[-2][0] == "tool/result"
    assert "private" not in json.dumps(trace) and "hidden" not in json.dumps(trace)
    return trace


if __name__ == "__main__":
    from mino_scout.runtime import script_actions, script_assertions, script_evidence
    assert "mino_scout.runtime.script_exec" not in sys.modules
    from mino_scout.runtime import script_exec as runtime
    assert runtime.guard_record_write is script_actions.guard_record_write
    with tempfile.TemporaryDirectory(prefix="scout-actions-") as tmp:
        base = Path(tmp)
        os.environ["MINO_SCOUT_DEV_HOME"] = str(base / "scout")
        events = exercise(runtime, base)
    print(f"OK: {len(events)} action, evidence, assertion and exception boundaries; offline only")
