#!/usr/bin/env python3
"""Offline lifecycle smoke; real temporary scripts, synthetic device and disposable records."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check_hooks(runtime, root: Path):
    root.mkdir()
    before = sys.path[:], sys.meta_path[:]
    trace = []
    def mark(step):
        trace.append(step)
        if step == "body":
            raise runtime.ScriptHalt("stop", reason_code="cancelled")
        if step.endswith("post"):
            raise ValueError(step)

    case = SimpleNamespace(_recorder=None, mark=mark)
    files = {
        "pretest.py": b"def pretest(case): case.mark('project-pre')",
        "posttest.py": b"def posttest(case): case.mark('project-post')",
        "example.py": (b"def pretest(case): case.mark('case-pre')\n"
                       b"def run(case): case.mark('body')\n"
                       b"def posttest(case): case.mark('case-post')"),
    }
    for name, data in files.items():
        (root / name).write_bytes(data)
    for snapshot in (None, files):
        if snapshot:
            (root / "example.py").write_text("raise RuntimeError('stale disk version')", encoding="utf-8")
        trace.clear()
        try:
            runtime._execute_hooks(root, "example.py", case, source_files=snapshot)
        except runtime.ScriptHalt as exc:
            assert exc.reason_code == "cancelled"
        else:
            raise AssertionError("cleanup replaced cancellation")
        assert trace == ["project-pre", "case-pre", "body", "case-post", "project-post"]
        assert before == (sys.path, sys.meta_path)
        assert not {"mino_project_pretest", "mino_project_posttest", "mino_case_run"} & sys.modules.keys()

    # This local sentinel must never execute, even when the user module is a captured snapshot.
    (root / "facebook_wda.py").write_text("raise AssertionError('loaded blocked module')", encoding="utf-8")
    with patch.dict(sys.modules):
        sys.modules.pop("facebook_wda", None)
        try:
            runtime._execute_hooks(root, "example.py", case, source_files={"example.py": b"import facebook_wda"})
        except runtime.ScriptAbort as exc:
            assert exc.reason_code == "script_forbidden"
        else:
            raise AssertionError("script import blocker missing")
    assert before == (sys.path, sys.meta_path)
    case.mark = lambda step: mark(step) if step != "body" else trace.append(step)
    trace.clear()
    try:
        runtime._execute_hooks(root, "example.py", case, source_files=files)
    except ValueError as exc:
        assert str(exc) == "case-post"
    else:
        raise AssertionError("cleanup failure lost after successful body")
    assert trace == ["project-pre", "case-pre", "body", "case-post", "project-post"]
    assert before == (sys.path, sys.meta_path)
    return trace


def check_attempts(runtime, base: Path):
    from hardening_fixture import GOOD, SOURCE, patch_source, prepare, record
    from mino_scout.runtime.records import RecordStore

    store = RecordStore(base / "records")
    repo = base / "repo"
    prepare(repo)
    table = [[SOURCE[k] for k in ("case_id", "preconditions", "steps", "expectations")]]
    unknown = runtime._failure(runtime.ScriptAbort("unresolved", reason_code="write_outcome_unknown",
        status="blocked", details={"execution_started": "unknown", "resource_isolated": True}), None)
    assert unknown["execution_started"] == "unknown" and unknown["resource_isolated"] and unknown["touched"]
    assert unknown["status"] == "blocked" and unknown["reason_code"] == "write_outcome_unknown"
    rows = []
    for mode, expected, reason in (
        ("normal", "pass", ""),
        ("cancel", "cancelled", "cancelled"),
        ("blocked", "blocked", "script_admission_failed"),
        ("cleanup", "pass", ""),
        ("restore", "blocked", "network_restore_unverified"),
    ):
        body = GOOD + ("\nimport adbutils\n" if mode == "blocked" else "")
        core, payload, channel = record(store, repo, body=body)
        lock_states = []
        def close():
            lock_states.append(runtime._RUN_LOCK.locked())
            if mode == "cleanup":
                raise OSError("simulated scratch cleanup failure")

        def restore(*, failed):
            raise OSError("simulated network restore failure")

        make_case = runtime.Case
        def factory(*args, **kwargs):
            lock_states.append(runtime._RUN_LOCK.locked())
            case = make_case(*args, **kwargs)
            case.assets = SimpleNamespace(close=close)
            if mode == "cancel":
                core._requests = SimpleNamespace(stopped=lambda run_id: run_id == payload.run_id)
            if mode == "restore":
                case._apps["offline-network"] = SimpleNamespace(key="app", _platform="android",
                    _ensure_build=lambda: None, _native_network=SimpleNamespace(close=restore))
            return case

        with patch.object(runtime, "Case", factory), patch_source(return_value={"table": table}):
            result = runtime.run(core, payload, repo, deadline=time.monotonic() + 15, stop=threading.Event())
        assert lock_states == [True, True] and not runtime._RUN_LOCK.locked()
        assert (result["status"], result["reason_code"]) == (expected, reason), (mode, result)
        if mode in {"cancel", "blocked"}:
            assert not channel.writes
        if mode == "restore":
            assert result["resource_isolated"]
        summary = store.finish(payload.task_id, payload.attempt_id, result)
        events = store.events(payload.task_id, payload.attempt_id, limit=1000)["items"]
        types = [event["type"] for event in events]
        assert ("asset/cleanup_gap" in types) == (mode == "cleanup")
        assert ("network/cleanup_gap" in types) == (mode == "restore")
        assert ("case/body_enter" in types) == result["case_body_started"]
        if expected == "pass":
            assert summary["execution_evidence"]["admission"]["passed"]
            assert summary["test_report"]["items"][0]["observation_id"]
        rows.append((mode, expected, reason, result["assertions"], channel.writes, types))
    return rows


if __name__ == "__main__":
    from mino_scout.runtime import script_hooks, script_lifecycle
    assert "mino_scout.runtime.script_exec" not in sys.modules
    from mino_scout.runtime import script_exec as runtime
    assert runtime._RUN_LOCK is script_lifecycle._RUN_LOCK
    assert runtime._execute_hooks is script_hooks._execute_hooks
    with tempfile.TemporaryDirectory(prefix="scout-script-lifecycle-") as tmp:
        base = Path(tmp)
        os.environ["MINO_SCOUT_DEV_HOME"] = str(base / "scout")
        check_hooks(runtime, base / "hooks")
        check_attempts(runtime, base)
    print("OK: lock, disk/snapshot hooks, isolation, import guard, cancellation, admission, cleanup and evidence")
