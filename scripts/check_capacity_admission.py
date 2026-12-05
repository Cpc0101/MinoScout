#!/usr/bin/env python3
"""Check Web capacity admission and durable cancel fencing using a synthetic worker."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.platform.web.web_v5 import WebV5Runtime
from mino_scout.runtime.records import RecordStore
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.script_records import ScriptRecords, dispatch
from mino_scout.server_comm.transport.node import _result_from_event


def roundtrip():
    base = dict(type=P.MsgType.REGISTER, msg_id="wire", ts="2026-12-05T00:00:00Z")
    empty = P.Register("node", "synthetic", "mac", "0")
    wire = P.dumps(P.Envelope(payload=empty, **base))
    for field in ("tool_tasks_version", "capability_revision", "plugins_ready", "record_api_version"):
        assert field not in wire["payload"]
    assert P.dumps(P.loads(wire)) == wire
    present = replace(empty, plugins_ready=False, plugins=[], record_api_version=1, capability_revision="verified")
    wire = P.dumps(P.Envelope(payload=present, **base))
    assert wire["payload"]["plugins_ready"] is False and wire["payload"]["plugins"] == []
    assert wire["payload"]["record_api_version"] == 1 and wire["payload"]["capability_revision"] == "verified"
    assert P.dumps(P.loads(wire)) == wire
    hb = P.Heartbeat(node_id="node", uptime_sec=1, executors=[], executor_snapshot_version=1)
    wire = P.dumps(P.Envelope(payload=hb, **{**base, "type": P.MsgType.HEARTBEAT}))
    assert wire["payload"]["executors"] == [] and wire["payload"]["executor_snapshot_version"] == 1
    assert P.dumps(P.loads(wire)) == wire


def request(n):
    payload = P.ScriptRun(task_id="task-" + n, run_id="task-" + n, session_id="session-" + n,
                          attempt_id="attempt-" + n, owner_user_id="owner", case_id="C1", sn="webnode",
                          platform="web", repo_url="https://example.invalid/repo", revision="a"*40)
    req = P.Execute(run_id=payload.run_id, step_idx=-1, sn=payload.sn, capability_id=P.SCRIPT_SUBMIT_CAPABILITY,
                    params=asdict(payload), device_hint={P.SCRIPT_ADMISSION_KEY: True}, platform="web")
    scope = {key: req.params[key] for key in ("task_id", "session_id", "attempt_id", "owner_user_id")}
    return req, scope


def main():
    roundtrip()
    with tempfile.TemporaryDirectory(prefix="scout-admission-check-") as path:
        store = RecordStore(Path(path) / "records")
        pool = WebV5Runtime(lanes=1)
        core = SimpleNamespace(_web_v5=pool, node_id="node", binding_guard=SimpleNamespace(process_generation="fixture"))
        manager = ScriptRecords.__new__(ScriptRecords)
        manager.core, manager.store, manager.owner, manager.origin = core, store, "owner", "https://example.invalid"
        manager.lock, manager.jobs, manager._admitting, manager.closed = RLock(), {}, {}, False
        manager._launch_admitted = Mock(side_effect=lambda _req, _payload, _timeout, summary, **_kw: summary)
        core._script_records = manager

        def submit(req):
            return _result_from_event(req, dispatch(core, req))

        req, scope = request("wait")
        pool.claim_external_state("other", run_id="other", kind="fixture")
        deferred = submit(req)
        assert deferred.status == P.EventStatus.PASS and P.script_admission_matches(deferred.data, "deferred", scope)
        assert deferred.data["reason_code"] == "scout_web_capacity"
        assert manager._launch_admitted.call_count == 0
        query = replace(req, capability_id="record.status", params=scope)
        assert submit(query).error == "record_not_found"
        assert len(list(store.pending())) == 0

        pool.release_external("other")
        with ThreadPoolExecutor(2) as workers:
            replies = list(workers.map(submit, (req, req)))
        assert all(reply.data["state"] == "accepted" for reply in replies)
        assert replies[0].data == replies[1].data and manager._launch_admitted.call_count == 1
        assert submit(query).data == replies[0].data  # Recover a lost submission ACK by querying the original ID.
        conflict = replace(req, params={**req.params, "revision": "b"*40})
        assert submit(conflict).error == "attempt_parameters_conflict"
        assert manager._launch_admitted.call_count == 1

        late, late_scope = request("late")
        first = submit(late)
        assert P.script_admission_matches(first.data, "deferred", late_scope)
        cancel = replace(late, capability_id="record.cancel", params={**late_scope, P.SCRIPT_ADMISSION_KEY: True})
        fenced = submit(cancel)
        assert P.script_admission_matches(fenced.data, "cancelled_before_accept", late_scope)
        pool.release_external(scope["attempt_id"])
        manager.store = RecordStore(Path(path) / "records")  # Reopen durable state.
        assert submit(late).data == fenced.data and submit(cancel).data == fenced.data
        assert submit(replace(cancel, params={**cancel.params, "session_id": "wrong"})).error == "attempt_parameters_conflict"
        assert manager._launch_admitted.call_count == 1 and pool.capacity()["lanes_free"] == 1
        scoped, scoped_ids = request("scoped")
        scope_rpc = replace(scoped, capability_id="record.admission_scope", params=scoped_ids)
        bound = submit(scope_rpc).data[P.SCRIPT_STORE_KEY]
        assert P.valid_record_store_id(bound)
        manager.store = RecordStore(Path(path) / "records")
        assert submit(scope_rpc).data[P.SCRIPT_STORE_KEY] == bound
        scoped = replace(scoped, device_hint={**scoped.device_hint, P.SCRIPT_STORE_KEY: bound})
        missing = submit(replace(scoped, capability_id="record.status",
                                 params={**scoped_ids, P.SCRIPT_STORE_KEY: bound}))
        assert P.script_admission_matches(missing.data, "not_accepted", scoped_ids)
        assert missing.data[P.SCRIPT_STORE_KEY] == bound
        accepted = submit(scoped)
        assert accepted.data[P.SCRIPT_STORE_KEY] == bound
        pool.release_external(scoped_ids["attempt_id"])
        shard = manager.store._folder(scoped_ids["task_id"])
        shard.rename(Path(path) / "removed-original")
        assert submit(scope_rpc).data[P.SCRIPT_STORE_KEY] != bound
        for call in (scoped, replace(scoped, capability_id="record.status",
                                    params={**scoped_ids, P.SCRIPT_STORE_KEY: bound}),
                     replace(scoped, capability_id="record.cancel", params={**scoped_ids,
                                    P.SCRIPT_STORE_KEY: bound, P.SCRIPT_ADMISSION_KEY: True})):
            assert submit(call).error == "record_store_changed"
        assert manager._launch_admitted.call_count == 2 and pool.capacity()["lanes_free"] == 1

        rollback, ids = request("rollback")
        bound_response = submit(replace(rollback, capability_id="record.admission_scope", params=ids))
        bound_id = bound_response.data[P.SCRIPT_STORE_KEY]
        rollback = replace(rollback, device_hint={**rollback.device_hint, P.SCRIPT_STORE_KEY: bound_id})
        status = replace(rollback, capability_id="record.status", params={**ids, P.SCRIPT_STORE_KEY: bound_id})
        old_absence = submit(status).data
        live = manager.store._folder(ids["task_id"]) / "records.sqlite3"
        backup = Path(path) / "pre-submit.sqlite3"
        from contextlib import closing
        with closing(sqlite3.connect(live)) as source, closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
        assert submit(rollback).data["state"] == "accepted"
        accepted_backup = Path(path) / "accepted.sqlite3"
        with closing(sqlite3.connect(live)) as source, closing(sqlite3.connect(accepted_backup)) as destination:
            source.backup(destination)
        assert manager.store.start(ids["task_id"], ids["attempt_id"])
        complete = manager.store.finish(ids["task_id"], ids["attempt_id"], {
            "status": "fail", "execution_started": "yes", "execution_stopped": True, "browser_closed": True,
            "reason_code": "synthetic_only",
        })
        with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(live)) as destination:
            source.backup(destination)
        manager.store = RecordStore(Path(path) / "records")
        restored = submit(status).data
        assert restored == old_absence and restored[P.SCRIPT_STORE_KEY] == bound_id
        assert manager._launch_admitted.call_count == 3
        with closing(sqlite3.connect(accepted_backup)) as source, closing(sqlite3.connect(live)) as destination:
            source.backup(destination)
        manager.store.recover()
        recovered = submit(status).data
        assert recovered["execution_started"] == "unknown" and recovered["resource_isolated"] is True
        assert manager._launch_admitted.call_count == 3
        if len(sys.argv) == 3 and sys.argv[1] == "--rollback-wire":
            Path(sys.argv[2]).write_text(json.dumps({"scope": bound_response.data, "absence": restored, "terminal": complete}))

    print("PASS: optional wire fields; single launch; ACK lookup; cancellation and store replacement; old SQLite backup retains the store ID but loses the attempt")


if __name__ == "__main__":
    main()
