#!/usr/bin/env python3
"""Exercise durable quarantine, version races and the real CLI redrive."""
import asyncio
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.cli import cmd_records
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.record_dead_letters import quarantine
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.transport.node import NodeTransport


async def check(root):
    store = RecordStore(root)
    owner = "fixture"
    task, attempt = "run", "attempt"
    meta = {"owner_user_id": owner, "node_id": "scout", "run_id": task, "sn": "fixture", "platform": "api",
            "record_store_id": store.admission_store_id(task)}
    store.create(task, attempt, meta, "contract")
    original = store.pending()[0]
    version = original["summary_version"]
    node = SimpleNamespace(core=SimpleNamespace(_script_records=SimpleNamespace(store=store, owner=owner)),
                           _ws=object())
    code, reply_id, ack = "record_not_found", task, False
    async def request(_kind, req, **kwargs):
        assert req.capability_id == "record.sync" and req.params == original
        return SimpleNamespace(payload=P.Result(run_id=reply_id, step_idx=-1,
            status=P.EventStatus.PASS if ack else P.EventStatus.FAIL,
            executor_used="nexus", error="" if ack else code, summary="fixture",
            data={"attempt_id": attempt, "ack_version": version} if ack else {"reason_code": code}))
    node._request = request
    for code, reply_id, expected in (("record_not_found", task, True),
                                     ("record_terminal_conflict", "foreign", True),
                                     ("record_terminal_conflict", task, False)):
        await NodeTransport._sync_records(node)
        assert bool(store.pending()) == expected
    store = RecordStore(root)
    assert not store.pending() and store.status(task, attempt)["sync_state"] == "pending"
    node.core._script_records.store = store
    common = ["--records-root", str(root.resolve()), "--task-id", task]
    output = io.StringIO()
    with redirect_stdout(output):
        assert cmd_records(["dead-letters", *common]) == 0
    row, = json.loads(output.getvalue())["dead_letters"]
    assert (row["attempt_id"], row["version"], row["reason"]) == (attempt, version, code)
    with redirect_stdout(io.StringIO()):
        assert cmd_records(["redrive", *common, "--attempt-id", attempt, "--version", str(version)]) == 0
    assert store.pending() == [original] and store.status(task, attempt)["state"] == original["state"]
    ack = True
    await NodeTransport._sync_records(node)
    assert not store.pending() and store.status(task, attempt)["sync_state"] == "acked"
    store.append(task, attempt, "fixture", {})
    newer = store.pending()[0]
    assert not quarantine(store, original, code)
    assert store.pending() == [newer]
    print("OK: transient/foreign reply retry, durable permanent rejection, list/redrive, ACK, stale version fence")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(check(Path(folder) / "execution"))
