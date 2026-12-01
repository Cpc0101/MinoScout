from __future__ import annotations

import pytest

from mino_scout.platform.web.web_v5 import (
    DEFAULT_WEB_LANES,
    MAX_WEB_LANES,
    WebV5Runtime,
    configured_lanes,
)


def test_configured_lanes_defaults_and_clamps(monkeypatch):
    monkeypatch.delenv("MINO_WEB_PLAYWRIGHT_LANES", raising=False)
    assert configured_lanes() == DEFAULT_WEB_LANES == 8

    monkeypatch.setenv("MINO_WEB_PLAYWRIGHT_LANES", "0")
    assert configured_lanes() == 1

    monkeypatch.setenv("MINO_WEB_PLAYWRIGHT_LANES", "999")
    assert configured_lanes() == MAX_WEB_LANES == 64

    monkeypatch.setenv("MINO_WEB_PLAYWRIGHT_LANES", "invalid")
    assert configured_lanes() == DEFAULT_WEB_LANES


def test_run_debug_and_script_share_one_finite_pool():
    runtime = WebV5Runtime(lanes=8)
    kinds = ["run", "debug", "script", "v5", "run", "debug", "script", "v5"]

    for index, kind in enumerate(kinds):
        assert runtime.claim_external_state(f"claim-{index}", run_id=f"run-{index}", kind=kind) == "created"

    assert runtime.capacity() == {
        "lanes_total": 8,
        "lanes_free": 0,
        "lanes_quarantined": 0,
    }
    assert runtime.claim_external_state("claim-8", run_id="run-8", kind="debug") == "busy"
    assert runtime.claim_external_state("claim-0", run_id="run-0", kind="run") == "reused"
    assert runtime.claim_external_state("claim-0", run_id="run-0", kind="debug") == "busy"

    assert runtime.release_external("claim-0") is True
    assert runtime.claim_external_state("claim-8", run_id="run-8", kind="debug") == "created"
    assert runtime.capacity()["lanes_free"] == 0


def test_quarantined_lane_consumes_shared_capacity():
    runtime = WebV5Runtime(lanes=2)
    assert runtime.claim_external_state("debug-1", run_id="debug-1", kind="debug") == "created"
    assert runtime.claim_external_state("run-2", run_id="run-2", kind="run") == "created"
    assert runtime.quarantine_external("debug-1") is True

    snapshot = runtime.capacity()
    assert snapshot == {
        "lanes_total": 2,
        "lanes_free": 0,
        "lanes_quarantined": 1,
    }
    assert runtime.claim_external_state("script-3", run_id="script-3", kind="script") == "busy"
    assert runtime.release_external("debug-1") is False
    assert runtime.claim_external_state("debug-1", run_id="debug-1", kind="debug") == "quarantined"


def test_active_claims_report_execution_labels_without_a_second_pool():
    runtime = WebV5Runtime(lanes=3)
    runtime.claim_external_state("run-1", run_id="run-1", kind="run")
    runtime.claim_external_state("debug-2", run_id="debug-2", kind="debug")
    runtime.claim_external_state("script-3", run_id="script-3", kind="script")

    assert runtime.active_claims() == [
        {"run_id": "run-1", "kind": "run"},
        {"run_id": "debug-2", "kind": "debug"},
        {"run_id": "script-3", "kind": "script"},
    ]
    with pytest.raises(ValueError, match="web_lane_count_invalid"):
        WebV5Runtime(lanes=65)


# ---- script submission waits for a shared lane ---------------------------

import threading
import time
from types import SimpleNamespace

from mino_scout.server_comm.script_records import (
    ScriptRecords,
    _WEB_LANE_WAIT_DEFAULT,
    _lane_wait_sec,
)


class _StubStore:
    def __init__(self):
        self.finished = []

    def finish(self, task_id, attempt_id, outcome):
        row = {"task_id": task_id, "attempt_id": attempt_id, **outcome}
        self.finished.append(row)
        return row


def _payload(attempt_id="a1"):
    return SimpleNamespace(attempt_id=attempt_id, session_id="s1", run_id="r1", task_id="t1")


def _records(lanes):
    records = object.__new__(ScriptRecords)
    records.core = SimpleNamespace(_web_v5=WebV5Runtime(lanes=lanes))
    records.store = _StubStore()
    return records


def test_lane_wait_defaults_and_clamps(monkeypatch):
    monkeypatch.delenv("MINO_WEB_LANE_WAIT_SEC", raising=False)
    assert _lane_wait_sec() == _WEB_LANE_WAIT_DEFAULT == 30.0

    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "5")
    assert _lane_wait_sec() == 5.0

    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "invalid")
    assert _lane_wait_sec() == _WEB_LANE_WAIT_DEFAULT

    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "-3")
    assert _lane_wait_sec() == 0.0

    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "999")
    assert _lane_wait_sec() == 300.0


def test_submission_waits_then_gets_lane_after_release(monkeypatch):
    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "0.6")
    records = _records(lanes=1)
    runtime = records.core._web_v5
    assert runtime.claim_external_state("other", run_id="r0", kind="script") == "created"

    started = time.monotonic()
    timer = threading.Timer(0.15, runtime.release_external, args=("other",))
    timer.start()
    try:
        state, index, refused = records._claim_web_lane(_payload(), 5.0)
    finally:
        timer.join()
    assert (state, index, refused) == ("created", 0, None)
    assert time.monotonic() - started >= 0.1


def test_submission_reports_busy_after_waiting(monkeypatch):
    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "0.15")
    records = _records(lanes=1)
    runtime = records.core._web_v5
    assert runtime.claim_external_state("other", run_id="r0", kind="script") == "created"

    started = time.monotonic()
    state, index, refused = records._claim_web_lane(_payload(), 5.0)
    elapsed = time.monotonic() - started

    assert state == "busy" and index is None
    assert refused and refused["reason_code"] == "resource_busy"
    assert records.store.finished[-1]["failure_stage"] == "admission"
    assert elapsed >= 0.1


def test_repeated_submission_reuses_its_own_lane(monkeypatch):
    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "0.2")
    records = _records(lanes=2)
    assert records._claim_web_lane(_payload(), 5.0) == ("created", 0, None)
    assert records._claim_web_lane(_payload(), 5.0) == ("reused", 0, None)


def test_quarantined_lane_is_reported(monkeypatch):
    monkeypatch.setenv("MINO_WEB_LANE_WAIT_SEC", "0.2")
    records = _records(lanes=1)
    runtime = records.core._web_v5
    runtime.claim_external_state("mine", run_id="r1", kind="script")
    runtime.quarantine_external("mine")

    state, index, refused = records._claim_web_lane(_payload("mine"), 5.0)
    assert state == "quarantined" and index is None
    assert refused["reason_code"] == "lane_quarantined"
    assert refused["resource_isolated"] is True
