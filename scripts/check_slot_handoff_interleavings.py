"""Offline slot-control race checks with disposable files, bounded barriers and simulated WS closure."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "MINO_SCOUT_HOME": directory, "MINO_SCOUT_DEV_HOME": directory, "MINO_HOST_INSTANCE_ID": "vm-a",
            "MINO_SLOT_NODE_ID": "edge000000000001", "MINO_SLOT_ROLE": "active", "MINO_SLOT_GENERATION": "1"}):
        from mino_scout import service
        from mino_scout.runtime import slot
        from mino_scout.runtime.execution_binding import BindingGuard
        from mino_scout.server_comm.transport.node import NodeTransport
        manager = NS(lock=threading.RLock(), _admitting={}, _entering_submissions=0, jobs={},
                     store=NS(handoff_blockers=lambda: (0, 0)))
        guard = BindingGuard()
        guard.set_connection("A")
        core = NS(node_id=slot.slot_node_id(), _script_records=manager, _update_io=0, _update_busy=False,
                  _lock=threading.RLock(), _update_busy_detail=lambda _: None, binding_guard=guard)
        with patch("mino_scout.config.resolve_runtime", return_value=("unused", "unused")):
            t = NodeTransport(core, nexus_url="unused", token="unused")
        service.write_pid()
        slot.request_drain(drain_request_id="d1")
        write_args = dict(state="draining", active_runs=[], devices=[], registered=True, drain_announced=True,
                          confirmed_request_id="d1", state_confirmed=True, node_connection_generation="A")
        try:
            yield slot, service, t, manager, write_args
        finally:
            for pool in (t._execution_pool, t._control_pool, t._wait_pool, t._device_pool):
                pool.shutdown(wait=True)


def late_scan():
    with fixture() as (slot, _, t, manager, fields):
        def delayed():
            entered.set()
            assert release.wait(3)
            return 0, 0
        entered, release = threading.Event(), threading.Event()
        manager.store.handoff_blockers = delayed
        async def exercise():
            job = asyncio.create_task(asyncio.to_thread(t._write_slot_status, **fields))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                t.core.binding_guard.set_connection("")
                t._write_slot_status(state="disconnected", active_runs=[], devices=[], registered=False, drain_announced=False)
            finally:
                release.set()
                await job
        asyncio.run(exercise())
        r = slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")
        assert not r["ok"], f"disconnected scan overwrote disconnect: {r}"


def scan_failure():
    with fixture() as (slot, _, t, manager, fields):
        t._write_slot_status(**fields)
        def failed():
            raise OSError("fixture read interrupted")
        manager.store.handoff_blockers = failed
        try:
            t._write_slot_status(**fields)
        except OSError:
            pass  # The heartbeat loop catches telemetry I/O errors.
        r = slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")
        assert not r["ok"], f"reused zero after failed scan: {r}"
        manager.store.handoff_blockers = lambda: (0, 0)
        t._write_slot_status(**fields)
        assert slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")["drained"]


def receipt_write_failure():
    with fixture() as (slot, _, t, manager, fields):
        t._write_slot_status(**fields)
        manager.store.handoff_blockers = lambda: (1, 0)
        with patch.object(slot, "_atomic_write_json", side_effect=OSError("temporary file unavailable")):
            t._write_slot_status(**fields)
        r = slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")
        assert not r["ok"], f"older zero receipt survived failed publish: {r}"


def superseded_snapshot():
    with fixture() as (slot, _, t, _, fields):
        t._write_slot_status(**fields)
        # request_drain takes the first control lock, wait_for_drain commits under the second.
        acquire = slot._control_lock
        count = 0
        @contextmanager
        def interleave():
            nonlocal count
            count += 1
            if count == 2:
                r = slot._read_json(slot.slot_status_file())
                slot._atomic_write_json(slot.slot_status_file(), {**r, "pending_record_sync": 1})
            with acquire():
                yield
        with patch.object(slot, "_control_lock", interleave):
            r = slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")
        assert not r["ok"], f"committed obsolete count despite newer blocking receipt: {r}"


def stop_without_pidfile():
    with fixture() as (slot, service, t, _, fields):
        with service.daemon_run_lock() as sole:
            assert sole
            t._write_slot_status(**fields)
            assert slot.wait_for_drain(timeout_sec=0, drain_request_id="d1")["drained"]
            service.clear_pid()
            r = slot.stop_slot(drain_request_id="d1", timeout_sec=0)
            assert not r["ok"], f"reported stopped while daemon owns process lock: {r}"
            status = slot.read_slot_status(records_root=slot.activation_file().parent / "empty")
            assert status["running"] and not status["registered"] and status["state"] == "retired", status
            assert status["pid"] == 0
            asyncio.run(asyncio.wait_for(t._local_stop_loop(), .8))
            assert t._stop.is_set()
        assert slot.stop_slot(drain_request_id="d1", timeout_sec=0)["stopped"]


def heartbeat_during_scan():
    from mino_scout.server_comm import protocol as P
    with fixture() as (_, _, t, manager, fields):
        entered, release = threading.Event(), threading.Event()
        scans, frames = [], []
        def delayed():
            scans.append(True)
            entered.set()
            assert release.wait(4)
            return 0, 0
        manager.store.handoff_blockers = delayed
        async def send(hb):
            frames.append(hb)
        async def ack(_, req, **kwargs):
            return NS(payload=P.Result(run_id="", step_idx=-1, status=P.EventStatus.PASS,
                                      executor_used="nexus", data=req.params))
        t._request, t._send_heartbeat = ack, send
        t._connection = t._keep_power = t._start_device_refresh = t._start_record_sync = lambda *a, **kw: None
        t._heartbeat_payload = lambda *a, **kw: NS(node_state="draining", active_runs=[], slot_managed=True,
            slot_generation=1, host_instance_id="vm-a", node_connection_generation=fields["node_connection_generation"])
        async def exercise():
            first = asyncio.create_task(t._tick_heartbeat())
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                done, _ = await asyncio.wait({first}, timeout=.3)
                assert first in done, "record scan holds heartbeat completion"
                for _ in range(3):
                    await asyncio.wait_for(t._tick_heartbeat(), .5)
                assert len(scans) == 1 and len(frames) == 4
            finally:
                release.set()
                await first
                if getattr(t, "_slot_status_task", None):
                    await t._slot_status_task
        with patch("mino_scout.tools.update.stale_process.ensure_process_matches_app_layer", return_value=False):
            asyncio.run(exercise())


if __name__ == "__main__":
    failed = []
    for check in (late_scan, scan_failure, receipt_write_failure, superseded_snapshot, stop_without_pidfile, heartbeat_during_scan):
        try:
            check()
        except AssertionError as error:
            failed.append(check.__name__)
            print(f"FAIL {check.__name__}: {error}")
        else:
            print("PASS", check.__name__)
    if failed:
        sys.exit(1)
