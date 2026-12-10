"""Offline Android ownership, transport, and executor checks."""
from __future__ import annotations

import json
import multiprocessing as mp
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.core import ScoutCore
from mino_scout.executors.adb_executor import AdbExecutor
from mino_scout.executors.base import DeviceRef, ExecutorContext
from mino_scout.platform.android import hierarchy as H, u2_broker as u2
from mino_scout.platform.android.ime_activity import activity
from mino_scout.runtime.records import RecordStore
from mino_scout.schemas import EventStatus, PlanEvent
from mino_scout.server_comm import protocol as P, script_records as records

XML = '<hierarchy><node text="Continue" class="android.widget.Button" bounds="[1,2][5,8]" /></hierarchy>'
BUSY = ("android_uiautomation_busy", "no")
STALE = ("android_uiautomation_observation_stale", "no")
UNKNOWN = ("android_uiautomation_write_unknown", "unknown")
IPC = ("android_uiautomation_ipc_unavailable", "unknown")
CLICK = {"x": 3, "y": 5, "observation": ""}
DUMP = {"anchor": False}


def end(sec=4):
    return time.monotonic() + sec


def fault(call):
    try:
        call()
    except u2.UiAutomationFault as exc:
        return exc.code, exc.started
    raise AssertionError("expected a typed UiAutomation fault")


def until(predicate, sec=5):
    timeout = end(sec)
    while not predicate():
        assert time.monotonic() < timeout, "condition did not become true"
        time.sleep(.01)


class OfflineSdk:
    def __init__(self):
        self.connects, self.clicks = Counter(), Counter()
        self.entered, self.release = threading.Event(), threading.Event()
        self.block, self.bad_read, self.empty_read, self.bad_ack = set(), set(), set(), set()

    def connect(self, serial):
        self.connects[serial] += 1

        def dump_hierarchy(*, compressed):
            assert not compressed
            if serial in self.bad_read:
                self.bad_read.remove(serial)
                raise OSError("lost device session")
            return '<hierarchy />' if serial in self.empty_read else XML

        return SimpleNamespace(serial=serial, dump_hierarchy=dump_hierarchy)

    def click_once(self, device, x, y, timeout):
        assert 0 < timeout <= u2.MAX_SECONDS and (x, y) == (3, 5)
        serial = device.serial
        self.clicks[serial] += 1
        if serial in self.block:
            self.entered.set()
            assert self.release.wait(10)
        if serial in self.bad_ack:
            raise OSError("acknowledgement lost")
        return True


def worker(pipe, report, serial, attempt, op, timeout):
    H.bind_worker(pipe, serial, "run-" + attempt, attempt)
    assert fault(lambda: u2.BROKER.call(serial, "dump", DUMP, deadline=end())) == (
        "android_uiautomation_worker_requires_broker", "no")
    with patch.object(H.BROKER, "call", side_effect=AssertionError("worker attempted direct SDK access")):
        if op == "wrong":
            result = fault(lambda: H.click_xy("not-this-device", 3, 5))
        elif op == "dump":
            dump = H.dump_ui_nodes(serial)
            result = (dump.ok, dump.nodes[0].text if dump.ok else dump.failure_code)
        else:
            try:
                H._broker_call(serial, "click", CLICK, end(timeout))
                result = "yes"
            except u2.UiAutomationFault as exc:
                result = (exc.code, exc.started)
        report.send(result)
    report.close()
    pipe.close()


def launch(ctx, serial, attempt, op, *, serve=True, timeout=6):
    parent, child = ctx.Pipe()
    report, sender = ctx.Pipe(False)
    proc = ctx.Process(target=worker, args=(child, sender, serial, attempt, op, timeout))
    proc.start()
    child.close()
    sender.close()
    stopped = threading.Event()
    thread = None
    if serve:
        thread = threading.Thread(target=u2.serve_worker, kwargs=dict(pipe=parent, serial=serial,
            run_id="run-" + attempt, attempt_id=attempt, stopped=stopped.is_set, write_allowed=lambda: True),
            daemon=True)
        thread.start()
    return parent, report, proc, stopped, thread


def receive(handles):
    pipe, report, proc, stopped, thread = handles
    try:
        assert report.poll(9), "worker did not send a result"
        value = report.recv()
        proc.join(4)
        assert proc.exitcode == 0, proc.exitcode
        return value
    finally:
        stopped.set()
        if proc.is_alive():
            proc.kill()
            proc.join(4)
        if thread is not None:
            thread.join(2)
            assert not thread.is_alive()
        report.close()
        pipe.close()


def other_instance(path):
    with patch.object(u2, "_owner_root", return_value=Path(path)), \
         patch.object(u2, "_Sdk", side_effect=AssertionError("foreign instance touched SDK")):
        print(json.dumps(fault(lambda: u2.BROKER.call("same", "dump", DUMP, deadline=end()))))


def same_owner(ctx, broker, sdk, lock_root):
    sdk.block.add("same")
    first = launch(ctx, "same", "first", "click")
    try:
        assert sdk.entered.wait(5)
        assert not activity.idle("same")
        second = launch(ctx, "same", "second", "click")
        distinct = launch(ctx, "different", "other", "dump")
        wrong = launch(ctx, "same", "wrong", "wrong")
        assert receive(second) == BUSY
        assert receive(distinct) == (True, "Continue")
        assert receive(wrong) == ("android_uiautomation_scope_mismatch", "no")
        assert fault(lambda: broker.call("same", "dump", DUMP, deadline=end())) == BUSY
        assert sdk.connects == {"same": 1, "different": 1} and sdk.clicks == {"same": 1}
    finally:
        sdk.release.set()
        assert receive(first) == "yes"
    assert broker.call("same", "dump", DUMP, deadline=end())["xml"] == XML
    assert sdk.connects["same"] == 1 and activity.idle("same")

    foreign = subprocess.run([sys.executable, "-B", __file__, "--foreign", str(lock_root)],
                             capture_output=True, text=True, timeout=8, check=True)
    assert tuple(json.loads(foreign.stdout)) == BUSY


def typed_private_pipe(ctx, sdk):
    parent, child = ctx.Pipe()
    stopped = threading.Event()
    thread = threading.Thread(target=u2.serve_worker, kwargs=dict(pipe=parent, serial="typed", run_id="run",
        attempt_id="attempt", stopped=stopped.is_set, write_allowed=lambda: True), daemon=True)
    thread.start()
    try:
        request = {"id": 1, "serial": "typed", "run_id": "foreign", "attempt_id": "attempt",
                   "op": "click", "args": CLICK, "deadline": end()}
        child.send_bytes(json.dumps(request).encode())
        assert child.poll(4)
        denied = json.loads(child.recv_bytes(4096))
        assert denied["error"] == "android_uiautomation_scope_mismatch" and denied["started"] == "no"
        request.update(id=2, run_id="run")
        wire = json.dumps(request).encode()
        child.send_bytes(wire)
        assert child.poll(4) and json.loads(child.recv_bytes(4096))["result"] == {"ok": True}
        child.send_bytes(wire)
        thread.join(4)
        assert not thread.is_alive() and sdk.clicks["typed"] == 1
    finally:
        stopped.set()
        child.close()
        thread.join(5)


def uncertain(ctx, broker, sdk, pool):
    sdk.block.add("late")
    sdk.entered.clear()
    sdk.release.clear()
    late = launch(ctx, "late", "late", "click", timeout=.4)
    try:
        assert sdk.entered.wait(5)
        assert receive(late)[1] == "unknown"
        assert sdk.clicks["late"] == 1
        assert broker.attempt_state("late", "late") == (True, True)
        assert fault(lambda: broker.call("late", "dump", DUMP, deadline=end())) == BUSY
    finally:
        sdk.release.set()
    until(lambda: broker.attempt_state("late", "late") == (False, True))
    assert fault(lambda: broker.call("late", "click", CLICK, deadline=end())) == STALE
    assert fault(lambda: broker.call("late", "dump", {"anchor": True}, deadline=end())) == STALE
    sdk.empty_read.add("late")
    assert fault(lambda: broker.call("late", "dump", DUMP, deadline=end()))[0] == "android_uiautomation_invalid_dump"
    assert fault(lambda: broker.call("late", "click", CLICK, deadline=end())) == STALE
    sdk.empty_read.clear()
    token = broker.call("late", "dump", DUMP, deadline=end(), scope="late")["observation"]
    call = lambda scope: broker.call("late", "click", {**CLICK, "observation": token}, deadline=end(), scope=scope)
    assert fault(lambda: call("wrong")) == STALE
    assert call("late") == {"ok": True}
    assert fault(lambda: call("late")) == STALE
    sdk.bad_read.add("late")
    assert fault(lambda: broker.call("late", "dump", DUMP, deadline=end())) == ("android_uiautomation_read_failed", "no")
    assert broker.call("late", "dump", DUMP, deadline=end())["xml"] == XML
    assert sdk.connects["late"] == 1 and sdk.clicks["late"] == 2

    dropped = launch(ctx, "drop", "drop", "click", serve=False, timeout=2)
    pipe = dropped[0]
    assert pipe.poll(5)
    request = json.loads(pipe.recv_bytes(4096))
    assert (request["serial"], request["run_id"], request["attempt_id"]) == ("drop", "run-drop", "drop")
    pipe.close()
    assert receive(dropped) == IPC
    assert sdk.clicks["drop"] == 0

    live = threading.Event()
    live.set()
    sdk.entered.clear()
    sdk.release.clear()
    sdk.block.add("fenced")
    result = pool.submit(fault, lambda: broker.call("fenced", "click", CLICK, deadline=end(), live=live.is_set))
    try:
        assert sdk.entered.wait(5)
        live.clear()
        assert result.result(2) == UNKNOWN
        assert fault(lambda: broker.call("fenced", "dump", DUMP, deadline=end())) == BUSY
    finally:
        sdk.release.set()
    until(lambda: broker.attempt_state("fenced", "") == (False, True))
    assert sdk.clicks["fenced"] == 1


def executor_never_replays(broker, sdk):
    runner = AdbExecutor()
    ctx = ExecutorContext(device=DeviceRef(sn="executor", platform="android", adb_serial="executor"), run_id="run")
    event = PlanEvent(seq=1, capability_id="input_text", params={"text": "Never", "point_policy": "node",
                       "target": {"text": "Continue"}, "fallback_xy": [20, 30], "x": 20, "y": 30})
    sdk.bad_ack.add("executor")
    with patch.object(H, "BROKER", broker), patch.object(runner, "_wm_size", return_value=(100, 100)), \
         patch.object(runner, "_adb_shell", side_effect=AssertionError("shell tap or input after uncertain click")) as shell:
        observed = runner.execute(event, ctx)
        assert observed.status == EventStatus.BLOCKED
        assert observed.raw_response["execution"]["execution_started"] == "unknown"
        assert observed.raw_response["execution_control"]["stop_run"] is True
        observed = runner.execute(event, ctx)
        assert observed.raw_response["execution"]["reason_code"] == STALE[0]
        assert observed.raw_response["execution"]["execution_started"] == "no"
        sdk.bad_ack.clear()
        assert H.dump_ui_nodes("executor").ok
        miss = event.model_copy(update={"params": {**event.params, "target": {"text": "Absent"}}})
        assert runner.execute(miss, ctx).status != EventStatus.PASS
        coordinate = event.model_copy(update={"params": {**event.params, "point_policy": "coordinate"}})
        with patch.object(runner, "_map_to_display", return_value=(3, 5)), \
             patch.object(H, "click_xy", side_effect=u2.UiAutomationFault(BUSY[0])):
            observed = runner.execute(coordinate, ctx)
            assert observed.raw_response["execution"]["reason_code"] == BUSY[0]
            assert observed.raw_response["execution"]["execution_started"] == "no"
        assert sdk.clicks["executor"] == 1 and not shell.called


def sdk_single_post():
    from uiautomator2 import core
    requests = []

    class LostReceipt:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def request(self, method, path, body, *, headers):
            requests.append((method, path, json.loads(body)))

        def getresponse(self):
            raise ConnectionResetError("disconnected after POST")

    sdk = u2._Sdk()
    dev = SimpleNamespace(_dev=object(), _device_server_port=9008)
    with patch.object(core, "AdbHTTPConnection", LostReceipt):
        try:
            sdk.click_once(dev, 3, 5, 1)
        except ConnectionResetError:
            pass
        else:
            raise AssertionError("transport was expected to lose its acknowledgement")
    assert requests == [("POST", "/jsonrpc/0", {"jsonrpc": "2.0", "id": 1, "method": "click", "params": [3, 5]})]

    # The same pinned SDK object may recover a read; the guarded click never calls this wrapper.
    sequence = []
    dev._debug = False
    dev.stop_uiautomator = lambda: sequence.append("stop")
    dev.start_uiautomator = lambda: sequence.append("start")

    def recoverable_read(_dev, _port, method, _params, _timeout, _debug):
        assert method == "dumpWindowHierarchy"
        sequence.append("read")
        if len(sequence) == 1:
            raise core.HTTPError("dead session")
        return XML

    with patch.object(core, "_jsonrpc_call", side_effect=recoverable_read):
        assert core.BasicUiautomatorServer.jsonrpc_call(dev, "dumpWindowHierarchy") == XML
    assert sequence == ["read", "stop", "start", "read"]


def record_worker(root, payload, req, pipe, stop, connected, changed, interrupted, launch, origin, legacy, u2_pipe):
    u2_pipe, mail_pipe = u2_pipe
    mail_pipe.close()
    assert launch.wait(5) and connected.is_set() and not changed.is_set()
    H.bind_worker(u2_pipe, req["device_hint"]["adb_serial"], payload["run_id"], payload["attempt_id"])
    store = RecordStore(Path(root), legacy_root=Path(legacy) if legacy is not None else None)
    assert store.start(payload["task_id"], payload["attempt_id"])
    assert H.dump_ui_nodes("manager").ok
    assert H.click_xy("manager", 3, 5) == (True, "u2")
    pipe.send({"kind": "result", "outcome": {"status": "pass", "execution_started": "yes"}})
    u2_pipe.close()
    pipe.close()


def record_integration(root, sdk):
    core = ScoutCore({}, node_id="fake")
    store = RecordStore(root / "records", legacy_root=root / "legacy")
    with patch.object(records.ScriptRecords, "_postrun_loop"), patch.object(records, "_worker", record_worker):
        manager = records.ScriptRecords(core, store, "fixture", "fixture", origin="https://fixture.invalid")
        manager.connection(True, "fixture-connection")
        payload = P.ScriptRun(run_id="run-scoped", task_id="task-scoped", session_id="session-scoped",
                attempt_id="attempt-scoped", case_id="fixture", sn="display-alias", platform="android",
                owner_user_id="fixture", repo_url="fixture", execution_timeout_sec=20)
        req = P.Execute(run_id=payload.run_id, step_idx=0, sn=payload.sn, capability_id="script.submit",
                        platform="android", params=asdict(payload), device_hint={"adb_serial": "manager"})
        try:
            manager.submit(req)
            until(lambda: store.status(payload.task_id, payload.attempt_id)["sealed"], 10)
            result = store.status(payload.task_id, payload.attempt_id)
            assert result["status"] == "pass" and result["execution_stopped"] is True, result
            assert sdk.connects["manager"] == sdk.clicks["manager"] == 1
        finally:
            manager.close()


def closes_before_broker_claim(broker, sdk, pool):
    reached, stopped = threading.Event(), threading.Event()

    def live():
        alive = not stopped.is_set()
        reached.set()
        return alive

    with broker._lock:
        result = pool.submit(fault, lambda: broker.call("closing", "click", CLICK, deadline=end(),
                                                        scope="closing", live=live))
        assert reached.wait(5)
        stopped.set()
    reason, started = result.result(5)
    assert "stopped" in reason and started == "no", (reason, started)
    assert sdk.connects["closing"] == sdk.clicks["closing"] == 0
    assert broker.attempt_state("closing", "closing") == (False, False)


def main():
    ctx, sdk, broker = mp.get_context("spawn"), OfflineSdk(), u2.UiAutomationBroker()
    with TemporaryDirectory(prefix="scout-u2-fixture-") as path, ThreadPoolExecutor(2) as pool:
        root = Path(path)
        with patch.object(u2, "BROKER", broker), patch.object(records, "android_u2", broker), \
             patch.object(u2, "_owner_root", return_value=root / "owners"), patch.object(u2, "_Sdk", return_value=sdk):
            same_owner(ctx, broker, sdk, root / "owners")
            closes_before_broker_claim(broker, sdk, pool)
            typed_private_pipe(ctx, sdk)
            uncertain(ctx, broker, sdk, pool)
            executor_never_replays(broker, sdk)
            record_integration(root, sdk)
    sdk_single_post()
    print("PASS: Android UiAutomation spawn owner, process lease, single POST, unknown receipt and recovery")


if __name__ == "__main__":
    mp.freeze_support()
    if len(sys.argv) == 3 and sys.argv[1] == "--foreign":
        other_instance(sys.argv[2])
    else:
        main()
