"""Offline lifecycle contract: real control files and record shards, simulated Nexus acknowledgements."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix="slot-contract-") as tmp, patch.dict(os.environ, {
        "MINO_SCOUT_DEV_HOME": tmp, "MINO_SCOUT_HOME": tmp, "MINO_HOST_INSTANCE_ID": "vm-a",
        "MINO_SLOT_NODE_ID": "edge000000000001", "MINO_SLOT_ROLE": "standby", "MINO_SLOT_GENERATION": "0",
    }):
        from mino_scout import config, service
        from mino_scout.runtime import slot
        from mino_scout.runtime.records import RecordStore
        from mino_scout.server_comm import protocol as P
        from mino_scout.server_comm.transport.node import NodeTransport

        assert slot.is_standby() and slot.slot_generation() == 0
        try:
            config.resolve_scout_id(override="anothernode")
        except ValueError:
            pass
        else:
            raise AssertionError("slot node override accepted")
        assert not slot.activate_slot(generation=2, timeout_sec=0)["ok"]
        assert slot.slot_role() == "active" and slot.slot_generation() == 2
        service.write_pid()
        store = RecordStore(Path(tmp) / "records")
        manager = NS(lock=threading.RLock(), _admitting={}, _entering_submissions=0, jobs={}, store=store)
        core = NS(node_id=slot.slot_node_id(), _script_records=manager, _update_io=0, _update_busy=False,
                  _lock=threading.RLock(), _update_busy_detail=lambda _: None,
                  binding_guard=NS(process_generation="p", connection_generation="connection"))
        transport = object.__new__(NodeTransport)
        transport.core, transport._slot_state_seq, transport._slot_state_ack = core, 0, None
        wrong_reply = True

        async def response(_, req, **kwargs):
            d = dict(req.params)
            if wrong_reply:
                d["state_seq"] -= 1
            return NS(payload=P.Result(run_id="", step_idx=-1, status=P.EventStatus.PASS,
                                       executor_used="nexus", summary="ok", data=d))
        transport._request = response

        def beat():
            hb = NS(node_state="draining" if slot.is_draining() else "online", active_runs=[], slot_managed=True,
                    slot_generation=2, host_instance_id="vm-a", node_connection_generation="connection")
            asyncio.run(transport._confirmed_slot_status(hb, []))

        def wait_h1():
            return slot.wait_for_drain(timeout_sec=0, drain_request_id="h1")
        beat()
        assert not slot.activate_slot(generation=2, timeout_sec=0)["ok"]
        wrong_reply = False
        worker = threading.Thread(target=lambda: (time.sleep(.05), beat()))
        worker.start()
        activated = slot.activate_slot(generation=2, timeout_sec=1)
        worker.join()
        assert activated["activated"] and activated["registered"] and activated["slot_generation"] == 2
        assert not wait_h1()["ok"]
        wrong_reply = True
        beat()
        assert not wait_h1()["ok"]
        wrong_reply = False
        manager._entering_submissions = 1
        beat()
        assert wait_h1()["reason"] == "pending_admissions_remaining"
        manager._entering_submissions = 0
        store.create("task", "attempt", {"owner_user_id":"user"}, "digest")
        beat()
        assert not wait_h1()["ok"]
        sealed = store._finish("task", "attempt", {"status": "pass"})
        beat()
        assert wait_h1()["reason"] == "pending_record_sync_remaining"
        store.acknowledge("task", "attempt", sealed["summary_version"])
        beat()
        good = slot._read_json(slot.slot_status_file())
        slot._atomic_write_json(slot.slot_status_file(), {**good, "pid_created_at": good["pid_created_at"] - 30})
        assert wait_h1()["reason"] == "slot_process_unconfirmed"
        slot._atomic_write_json(slot.slot_status_file(), good)
        assert wait_h1()["drained"]
        assert not slot.resume_slot(drain_request_id="wrong", timeout_sec=0)["ok"]
        assert not slot.resume_slot(drain_request_id="h1", timeout_sec=0)["ok"]
        # A retry must observe a confirmed post-resume state rather than the local marker.
        worker = threading.Thread(target=lambda: (time.sleep(.05), beat()))
        worker.start()
        resumed = slot.resume_slot(drain_request_id="h1", timeout_sec=1)
        worker.join()
        assert resumed["resumed"] and resumed["registered"] and resumed["drain_request_id"] == "h1"
        worker = threading.Thread(target=lambda: (time.sleep(.05), beat()))
        worker.start()
        assert slot.activate_slot(generation=2, timeout_sec=1)["activated"]
        worker.join()
        assert not slot.stop_slot(drain_request_id="h1", timeout_sec=0)["ok"]
        slot.request_drain(drain_request_id="h2")
        beat()
        assert slot.wait_for_drain(drain_request_id="h2", timeout_sec=0)["drained"]
        service.clear_pid()
        assert slot.stop_slot(drain_request_id="h2", timeout_sec=0)["stopped"]
        assert slot.is_standby() and slot.slot_role() == "retired"
        assert slot._activation_state()["slot_generation"] == 2

        os.environ.update(MINO_ALLOW_PRIVATE_NEXUS="1", MINO_ALLOW_INSECURE_HTTP="1", MINO_NODE_TOKEN="fixture")
        os.environ.pop("MINO_NODE_TOKEN_ORIGIN", None)
        for origin in ("http://edge.invalid", "https://edge.invalid"):
            try:
                config.resolve_runtime(nexus=origin, config={})
            except ValueError:
                continue
            raise AssertionError("unbound credential accepted")
        os.environ["MINO_NODE_TOKEN_ORIGIN"] = "https://edge.invalid"
        assert config.resolve_runtime(nexus="https://edge.invalid", config={}) == ("wss://edge.invalid/node", "fixture")

        # Unmanaged REGISTERED nodes never send slot.state_ack until explicitly drained.
        os.environ.pop("MINO_SLOT_NODE_ID")
        os.environ.pop("MINO_HOST_INSTANCE_ID")
        slot.clear_drain_on_startup()
        service.write_pid()
        hb = NS(node_state="", active_runs=[], slot_managed=False, slot_generation=0,
                host_instance_id="", node_connection_generation="ordinary-connection")
        core.binding_guard.connection_generation = hb.node_connection_generation
        seq = transport._slot_state_seq
        asyncio.run(transport._confirmed_slot_status(hb, []))
        assert transport._slot_state_seq == seq
        assert slot.read_slot_status(records_root=store.root)["registered"]
        slot.request_drain(drain_request_id="manual")
        assert not slot.read_slot_status(records_root=store.root)["registered"]
        service.clear_pid()

    print("slot handoff receipt and credential checks passed")


if __name__ == "__main__":
    main()
