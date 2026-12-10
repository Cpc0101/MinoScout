"""Offline IME admission smoke: no real ADB, Nexus or business scripts."""
from __future__ import annotations

import multiprocessing
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.core import ScoutCore, _event_from_execute
from mino_scout.executors.base import make_event_result, now_iso
from mino_scout.platform.android import adb_ime
from mino_scout.platform.android.ime_activity import activity
from mino_scout.runtime.records import RecordStore
from mino_scout.schemas import EventStatus
from mino_scout.server_comm import protocol as P, script_dispatch, script_records


def phone(serial):
    return P.DeviceManifest(sn=serial, platform="android", channels={"adb": "connected"})


def request(serial, capability="tap"):
    return P.Execute(run_id="run", step_idx=1, sn="display-alias", device_id="another-alias",
                     capability_id=capability, platform="android", device_hint={"adb_serial": serial})


def submission(serial, run, *, display="display-alias"):
    payload = P.ScriptRun(run_id=run, task_id=run, attempt_id=run, session_id=run,
                          case_id="fixture", sn=display, platform="android",
                          owner_user_id="fixture", repo_url="fixture", execution_timeout_sec=30)
    return P.Execute(run_id=run, step_idx=0, sn=payload.sn, capability_id="script.submit",
                     platform="android", params=asdict(payload), device_hint={"adb_serial": serial})


def repair(serial):
    return {"ok": True, "serial": serial}


def handled(req):
    return make_event_result(_event_from_execute(req), status=EventStatus.PASS, executor_used="fixture",
        started_at=now_iso(), elapsed_ms=0, summary="executed",
        raw_response={"execution": {"execution_started": "yes", "phase": "completed"}})


def direct(serial, run, cap="tap", *, timeout=5.0):
    return replace(request(serial, cap), run_id=run, sn="direct-display-" + run, timeout_sec=timeout)


def busy(result):
    assert result.status is EventStatus.BLOCKED, result
    assert result.raw_response["execution"] == {"execution_started": "no", "phase": "admission",
                                                "reason_code": "resource_busy"}, result


def fixture_worker(_store, _payload, _request, pipe, stop, _connected, _changed, _interrupted, launch, _origin, _legacy_root=None, u2_pipe=None):
    if isinstance(u2_pipe, tuple):
        u2_pipe, mail = u2_pipe
        mail.close()
    if u2_pipe is not None:
        u2_pipe.close()
    assert launch.wait(5)
    assert stop.wait(10)
    pipe.send({"kind": "result", "outcome": {"status": "pass", "execution_started": "yes"}})
    pipe.close()


def test_detection_and_direct(core, pool):
    managed = phone("managed")
    with patch.object(core, "discover_devices", return_value=[managed]):
        assert core.ensure_android_adb_keyboard_on_startup()[0]["drift_detected"]
    assert core.ensure_adb_keyboard_for_serials(["managed"], reason="adb_reconnect")[0]["read_only"]
    assert core.ensure_adb_keyboard_drift_check([phone("managed-drift")])[0]["drift_detected"]

    entered, release = threading.Event(), threading.Event()

    def action(req):
        if req.device_hint["adb_serial"] == "direct":
            entered.set()
            assert release.wait(5)
        return "executed"

    with patch.object(adb_ime, "ensure_adb_keyboard", side_effect=repair) as mutation:
        with patch.object(core, "_dispatch", side_effect=action):
            future = pool.submit(core._execute_body, request("direct"))
            try:
                assert entered.wait(5)
                assert core.ensure_adb_keyboard_drift_check([phone("direct")], repair_idle=True) == []
                assert "direct" not in core._adb_ime_last_check
                assert not mutation.called
                assert core.ensure_adb_keyboard_drift_check([phone("other")], repair_idle=True) == [repair("other")]
            finally:
                release.set()
            assert future.result(5) == "executed"
            assert core.ensure_adb_keyboard_drift_check([phone("direct")], repair_idle=True) == [repair("direct")]
            assert mutation.call_count == 2

    entered, release = threading.Event(), threading.Event()

    def repairing(serial):
        entered.set()
        assert release.wait(5)
        return repair(serial)

    with patch.object(adb_ime, "ensure_adb_keyboard", side_effect=repairing):
        future = pool.submit(core.ensure_adb_keyboard_drift_check, [phone("maintenance")], repair_idle=True)
        try:
            assert entered.wait(5)
            with patch.object(core, "_dispatch", return_value="executed") as dispatch:
                refused = core._execute_body(request("maintenance"))
                assert refused.status is EventStatus.BLOCKED
                assert refused.raw_response["execution"]["execution_started"] == "no"
                assert not dispatch.called, "same physical serial was dispatched during repair"
                assert core._execute_body(request("unrelated")) == "executed"
                assert core._execute_body(request("maintenance", "cancel_run")) == "executed"
            with patch.object(script_dispatch, "_lease", side_effect=AssertionError("unexpected lease")):
                refused = script_dispatch.accept(core, submission("maintenance", "legacy"))
            assert refused.status is EventStatus.BLOCKED
        finally:
            release.set()
        assert future.result(5) == [repair("maintenance")]


def test_durable_admission(core, pool):
    original = multiprocessing.get_context("spawn")

    def process(**kwargs):
        return original.Process(**{**kwargs, "target": fixture_worker})

    driver = SimpleNamespace(Event=original.Event, Pipe=original.Pipe, Process=process)
    with TemporaryDirectory() as root, patch.object(script_records.ScriptRecords, "_postrun_loop"):
        store = RecordStore(Path(root))
        manager = script_records.ScriptRecords(core, store, "fixture", "fixture", origin="https://fixture.invalid")
        created, create_now = threading.Event(), threading.Event()
        real_create = store.create

        def delayed_create(*args, **kwargs):
            created.set()
            assert create_now.wait(5)
            return real_create(*args, **kwargs)

        try:
            with activity.maintain("reserved") as admitted:
                assert admitted
                result = manager.submit(submission("reserved", "blocked"))
                assert result["status"] == "blocked" and result["reason_code"] == "resource_busy", result
                assert "blocked" not in manager.jobs
            with patch.object(store, "create", side_effect=delayed_create), patch.object(
                    script_records.multiprocessing, "get_context", return_value=driver):
                with patch.object(adb_ime, "ensure_adb_keyboard", side_effect=repair) as mutation:
                    future = pool.submit(manager.submit, submission("leased", "leased"))
                    try:
                        assert created.wait(5), "did not reach durable admission"
                        assert core.ensure_adb_keyboard_drift_check([phone("leased")], repair_idle=True) == []
                    finally:
                        create_now.set()
                    future.result(5)
                    with manager.lock:
                        job = manager.jobs["leased"]
                    assert core.ensure_adb_keyboard_drift_check([phone("leased")], repair_idle=True) == []
                    assert not mutation.called
                    with patch.object(core, "_dispatch", side_effect=handled) as dispatch:
                        busy(core.execute(direct("leased", "script-vs-direct")))
                        refused = manager.submit(submission("leased", "script-vs-script", display="other-display"))
                        assert refused["reason_code"] == "resource_busy" and refused["execution_started"] == "no", refused
                        assert core.execute(direct("parallel", "parallel")).status is EventStatus.PASS
                        assert dispatch.call_count == 1
                    job["stop"].set()
                    job["monitor"].join(10)
                    assert not job["monitor"].is_alive()
                    assert store.status("leased", "leased")["sealed"]
                    with patch.object(core, "_dispatch", side_effect=handled):
                        assert core.execute(direct("leased", "after-script")).status is EventStatus.PASS
                    assert core.ensure_adb_keyboard_drift_check([phone("leased")], repair_idle=True) == [repair("leased")]
                    with patch("mino_scout.runtime.worker_stop.stopped", return_value=False):
                        manager.submit(submission("unproved", "unproved"))
                        with manager.lock:
                            job = manager.jobs["unproved"]
                        job["stop"].set()
                        job["monitor"].join(10)
                        assert not job["monitor"].is_alive()
                        assert store.status("unproved", "unproved")["resource_isolated"]
                        with patch.object(core, "_dispatch", side_effect=AssertionError("isolated action dispatched")):
                            busy(core.execute(direct("unproved", "unproved-direct")))
                        assert core.ensure_adb_keyboard_drift_check([phone("unproved")], repair_idle=True) == []
                        assert mutation.call_count == 1
        finally:
            manager.close()


def test_direct_claims(core, pool):
    entered, release = threading.Event(), threading.Event()

    def action(req):
        if req.run_id in {"blocked-write", "blocked-read"}:
            entered.set()
            assert release.wait(5)
        return handled(req)

    with TemporaryDirectory() as root, patch.object(script_records.ScriptRecords, "_postrun_loop"), patch.object(
            core, "_dispatch", side_effect=action) as dispatch:
        manager = script_records.ScriptRecords(core, RecordStore(Path(root)), "fixture", "fixture", origin="https://fixture.invalid")
        original = pool.submit(core.execute, direct("contested", "blocked-write", timeout=.4))
        try:
            assert entered.wait(5)
            refused = manager.submit(submission("contested", "direct-vs-script", display="script-display"))
            assert refused["reason_code"] == "resource_busy" and refused["execution_started"] == "no", refused
            busy(core.execute(direct("contested", "direct-vs-direct")))
            assert core.execute(direct("independent", "independent")).status is EventStatus.PASS
            timed_out = original.result(5)
            assert timed_out.raw_response["execution_control"]["resource_isolated"], timed_out
            busy(core.execute(direct("contested", "before-late-success")))
        finally:
            release.set()
            manager.close()
        from mino_scout.runtime.worker_probe import _wait
        _wait(lambda: core._requests.active("blocked-write"), lambda active: not active)
        busy(core.execute(direct("contested", "after-late-success")))
        assert not activity.idle("contested"), "IME repair must also respect a quarantined write"
        assert dispatch.call_count == 2
        from mino_scout.platform.android.u2_broker import BROKER
        shot = handled(direct("contested", "after-stop-shot", "screenshot"))
        shot.raw_response["image_base64"] = "fixture"
        with patch.object(core, "_dispatch", return_value=shot), patch.object(
                BROKER, "attempt_state", return_value=(False, True)) as backend:
            assert core.execute(direct("contested", "shot-pending-sdk-proof", "screenshot")).status is EventStatus.PASS
            backend.assert_called_with("contested", "")
            busy(core.execute(direct("contested", "sdk-still-uncertain")))
            backend.return_value = (False, False)
            assert core.execute(direct("contested", "after-sdk-proof", "screenshot")).status is EventStatus.PASS
            assert core.execute(direct("contested", "released-after-sdk-proof")).status is EventStatus.PASS

    entered.clear()
    release.clear()
    with patch.object(core, "_dispatch", side_effect=action):
        read = pool.submit(core.execute, direct("read-serial", "blocked-read", "screenshot", timeout=.1))
        try:
            assert entered.wait(5)
            assert read.result(5).status is EventStatus.FAIL
            busy(core.execute(direct("read-serial", "write-after-read-timeout")))
        finally:
            release.set()
        _wait(lambda: activity.idle("read-serial"), bool)
        assert core.execute(direct("read-serial", "read-completed")).status is EventStatus.PASS

    entered.clear()
    release.clear()
    with ThreadPoolExecutor(max_workers=1) as executor, patch.object(core, "_pool", executor), patch.object(
            core, "_dispatch", side_effect=handled) as dispatch:
        def occupy_executor():
            entered.set()
            assert release.wait(5)

        running = executor.submit(occupy_executor)
        try:
            assert entered.wait(5)
            core.execute(direct("queued", "queued-timeout", timeout=.01))
            assert not dispatch.called
        finally:
            release.set()
        running.result(5)
        assert core.execute(direct("queued", "after-queued-timeout")).status is EventStatus.PASS
        assert dispatch.call_count == 1

    def reject_submit(*_):
        raise RuntimeError("submit fixture")

    with patch.object(core, "_pool", SimpleNamespace(submit=reject_submit)):
        try:
            core.execute(direct("submit-unknown", "submit-error"))
        except RuntimeError as exc:
            assert str(exc) == "submit fixture"
        else:
            raise AssertionError("submission failure was hidden")
    with patch.object(core, "_dispatch", side_effect=AssertionError("uncertain submission admitted")):
        busy(core.execute(direct("submit-unknown", "after-submit-error")))


def main():
    core = ScoutCore({"adb": object()}, node_id="fixture")
    with ThreadPoolExecutor(max_workers=2) as pool, patch.object(
        adb_ime, "current_default_ime", return_value="system/.Ime",
    ), patch.object(adb_ime, "package_installed", return_value=True), patch.object(
        adb_ime, "ensure_adb_keyboard", side_effect=AssertionError("read-only path attempted repair"),
    ) as default_mutation:
        test_detection_and_direct(core, pool)
        test_durable_admission(core, pool)
        test_direct_claims(core, pool)
        default_mutation.assert_not_called()
    print("OK: IME admission; same-serial direct and spawn-worker ownership, parallel serials, stop proof and unknown-write isolation")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
