"""Offline record-index crash, version, pagination and read-only checks."""
from __future__ import annotations

import base64
import hashlib
import json
import multiprocessing as mp
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime.records import RecordStore
from mino_scout.server_comm import protocol as P, script_records


OWNER = {"owner_user_id": "fixture"}


def crash(root, stage, version):
    store = RecordStore(Path(root))
    if stage == "marker":
        mark = store._pending_index.mark

        def stop_after_mark(task, attempt):
            mark(task, attempt)
            os._exit(71)

        store._pending_index.mark = stop_after_mark
    if stage == "ack":
        store._prune_pending = lambda *args, **kwargs: os._exit(73)
        store.acknowledge("task", "attempt", version)
    store.append("task", "attempt", "fixture/event", {"stage": stage})
    os._exit(72)


def run_child(ctx, target, args, expected):
    worker = ctx.Process(target=target, args=args)
    worker.start()
    try:
        worker.join(10)
        assert worker.exitcode == expected, worker.exitcode
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()


def crash_and_race(root):
    ctx = mp.get_context("spawn")
    store = RecordStore(root)
    accepted, _ = store.create("task", "attempt", OWNER, "hash")
    ver = accepted["summary_version"]
    store.acknowledge("task", "attempt", ver)
    assert not store.pending()

    run_child(ctx, crash, (str(root), "marker", ver), 71)
    assert store._pending_index.candidates(10, None) == [("task", "attempt")]
    assert store.status("task", "attempt")["summary_version"] == ver and not store.pending()
    assert not store._pending_index.candidates(10, None)

    run_child(ctx, crash, (str(root), "published", ver), 72)
    sent = store.pending()[0]["summary_version"]
    assert sent > ver
    run_child(ctx, crash, (str(root), "ack", sent), 73)
    assert store._pending_index.candidates(10, None) and not store.pending()
    assert not store._pending_index.candidates(10, None)

    writer = RecordStore(root)
    for inside_prune_lock in (False, True):
        store.append("task", "attempt", "fixture/event", {})
        sent = store.pending()[0]["summary_version"]
        reached, release = threading.Event(), threading.Event()
        # Pause either just after ACK commit or while pruning holds BEGIN IMMEDIATE.
        target, name = ((store._pending_index, "remove") if inside_prune_lock else (store, "_prune_pending"))
        real = getattr(target, name)

        def pause(*args, **kwargs):
            reached.set()
            assert release.wait(5)
            return real(*args, **kwargs)

        with ThreadPoolExecutor(2) as pool, patch.object(target, name, side_effect=pause):
            ack = pool.submit(store.acknowledge, "task", "attempt", sent)
            try:
                assert reached.wait(5)
                publish = pool.submit(writer.append, "task", "attempt", "fixture/event", {"new": True})
                if not inside_prune_lock:
                    publish.result(5)
                else:
                    assert not publish.done()
            finally:
                release.set()
            ack.result(5)
            publish.result(5)
        assert store.pending()[0]["summary_version"] > sent


def legacy_worker(store_root, payload, _request, pipe, _stop, _connected, _changed, _interrupted, launch, _origin, legacy_root, local_pipe=None, desktop_identity=None):
    if isinstance(local_pipe, tuple):
        local_pipe, mail = local_pipe
        mail.close()
    if local_pipe is not None:
        local_pipe.close()
    assert launch.wait(5)
    store = RecordStore(Path(store_root), legacy_root=Path(legacy_root))
    assert store.start(payload["task_id"], payload["attempt_id"])
    store.append(payload["task_id"], payload["attempt_id"], "fixture/legacy_worker", {})
    pipe.send({"kind": "result", "outcome": {"status": "pass", "execution_started": "no"}})
    pipe.close()


def legacy_and_rebuild(root):
    legacy = RecordStore(root / "old")
    legacy.create("old:case", "history", OWNER, "hash")
    legacy._finish("old:case", "history", {"status": "pass"})
    current = RecordStore(root / "current", legacy_root=legacy.root)
    current.recover()
    assert current.pending_page(owner="fixture")[0][0]["attempt_id"] == "history"
    current.acknowledge("old:case", "history", current.pending()[0]["summary_version"])
    native = mp.get_context("spawn")

    def process(**kwargs):
        return native.Process(**{**kwargs, "target": legacy_worker})

    driver = SimpleNamespace(Event=native.Event, Pipe=native.Pipe, Process=process)
    core = SimpleNamespace(node_id="fixture", binding_guard=SimpleNamespace(process_generation="fixture"))
    with patch.object(script_records.ScriptRecords, "_postrun_loop"), patch.object(
            script_records.multiprocessing, "get_context", return_value=driver):
        manager = script_records.ScriptRecords(core, current, "fixture", "fixture", origin="https://fixture.invalid")
        try:
            script = P.ScriptRun(run_id="oldcase", task_id="old:case", attempt_id="child", session_id="session",
                                 case_id="fixture", sn="fixture", platform="mac", repo_url="fixture", **OWNER)
            request = P.Execute(run_id=script.run_id, step_idx=-1, sn=script.sn, platform=script.platform,
                                capability_id="script.submit", params=asdict(script))
            manager.submit(request)
            with manager.lock:
                monitor = manager.jobs["child"]["monitor"]
            monitor.join(10)
            assert not monitor.is_alive()
            assert current.pending_page(owner="fixture")[0][0]["attempt_id"] == "child"
            assert legacy.events("old:case", "child", types=["fixture/legacy_worker"])["items"]
            assert not (current.root / "old%3Acase").exists()
        finally:
            manager.close()

    # Simulate writing the old durable outbox while rolled back to the legacy binary.
    with patch.object(current._pending_index, "mark"):
        current.create("rollback", "old-outbox", OWNER, "hash")
        current._finish("rollback", "old-outbox", {"status": "pass"})
    reopened = RecordStore(current.root, legacy_root=legacy.root)
    reopened.recover()
    assert {s["attempt_id"] for s in reopened.pending()} == {"child", "old-outbox"}
    reopened.recover()
    assert {s["attempt_id"] for s in reopened.pending()} == {"child", "old-outbox"}


def indexed_pages(root):
    store = RecordStore(root)
    for i in range(36):
        task = f"history{i:03}"
        store.create(task, "finished", OWNER, "hash")
        terminal = store._finish(task, "finished", {"status": "pass"})
        store.acknowledge(task, "finished", terminal["summary_version"])
    store.recover()
    store.create("wrong-owner", "attempt", {"owner_user_id": "other"}, "hash")
    good, _ = store.create("zz-good", "attempt", OWNER, "hash")
    store_id = store.admission_store_id("wrong-store")
    store.create("wrong-store", "attempt", {**OWNER, "record_store_id": "wrong"}, "hash")
    store.create("valid-store", "attempt", OWNER, "hash")
    valid_id = store.admission_store_id("valid-store")
    store.update_metadata("valid-store", "attempt", {"record_store_id": valid_id})
    try:
        store.acknowledge("valid-store", "attempt", 1, expected_store_id=store_id)
    except ValueError as exc:
        assert str(exc) == "record_store_changed"
    else:
        raise AssertionError("ACK crossed a store boundary")

    (root / "bad-db").mkdir()
    (root / "bad-db" / "records.sqlite3").write_bytes(b"not a SQLite record")
    store._pending_index.mark("bad-db", "attempt")
    for i in range(70):
        store._pending_index.mark(f"missing{i:03}", "attempt")
    with patch.object(store, "_folders", side_effect=AssertionError("heartbeat scanned history")), patch.object(
            store, "_db", wraps=store._db) as db:
        first, cursor = store.pending_page(4, owner="fixture")
        assert not first and cursor and db.call_count == 64
        second, _ = store.pending_page(4, cursor, owner="fixture")
        assert [r["task_id"] for r in second] == ["valid-store", "zz-good"]
        assert second[-1]["summary_version"] == good["summary_version"]
    assert ("bad-db", "attempt") in store._pending_index.candidates(100, None)


def readonly_events(root):
    store = RecordStore(root)
    body = {"action_seq": 9, "effect_class": "write", "capability_id": "fixture",
            "message": "一" * 420_000, "source_ref": "超" * 3000, "password": "fixture-secret"}
    for attempt in ("legacy", "other"):
        store.create("event", attempt, OWNER, attempt)
        store.append("event", attempt, "fixture/info", {"message": "x" * 3000})
        seq = store.append("event", attempt, "tool/call", body)
    old = store.artifact("event", "legacy", b"legacy", "application/json")
    with store._db("event") as writer:
        writer.execute("BEGIN")
        data = writer.execute("SELECT data FROM events WHERE attempt_id=? AND seq=?", ("legacy", seq)).fetchone()[0].encode()
        before = {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in root.rglob("*") if p.is_file() and not p.name.endswith("-shm")}
        queries = []
        live_db = store._db

        def tracked(*args, **kwargs):
            assert kwargs["query_only"] is True
            db = live_db(*args, **kwargs)
            assert db.execute("PRAGMA query_only").fetchone()[0]
            db.set_trace_callback(queries.append)
            return db

        with (
            patch.object(store, "_db", side_effect=tracked),
            patch.object(store, "artifact", side_effect=AssertionError("GET wrote an artifact")),
            patch("mino_scout.runtime.records.os.fsync", side_effect=AssertionError("GET called fsync")),
        ):
            first = store.events("event", "legacy", max_bytes=4096)
            assert first["has_more"] and first["next_seq"] < seq

            def read():
                page = store.events("event", "legacy", after_seq=first["next_seq"], max_bytes=4096)
                assert len(json.dumps(page, ensure_ascii=False).encode()) <= 4096
                ref = page["items"][0]["payload"]
                assert ref["detail_in_artifact"] and ref["action_seq"] == 9 and "source_ref" not in ref
                chunks = (store.read_artifact("event", "legacy", ref["artifact_id"], offset=i, length=256000)
                          for i in range(0, len(data), 256000))
                restored = b"".join(base64.b64decode(part["data_base64"]) for part in chunks)
                assert restored == data and b"fixture-secret" not in restored
                assert hashlib.sha256(restored).hexdigest() == ref["sha256"]
                return ref

            with ThreadPoolExecutor(3) as threads:
                refs = [job.result(10) for job in [threads.submit(read) for _ in range(3)]]
            assert all(ref == refs[0] for ref in refs)
            for wrong_attempt, wrong_ref in (("other", refs[0]["artifact_id"]), ("legacy", f"e_{seq}_" + "0" * 64)):
                try:
                    store.read_artifact("event", wrong_attempt, wrong_ref)
                except FileNotFoundError:
                    pass
                else:
                    raise AssertionError("virtual reference crossed scope or accepted a forged digest")
            assert base64.b64decode(store.read_artifact("event", "legacy", old["artifact_id"])["data_base64"]) == b"legacy"
            assert not any(q.lstrip().split()[0].upper() not in {"BEGIN", "SELECT", "COMMIT", "ROLLBACK"} for q in queries)
        after = {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in root.rglob("*") if p.is_file() and not p.name.endswith("-shm")}
        assert before == after, (before.keys(), after.keys())


def leave_recoverable_wal(root):
    store = RecordStore(Path(root))
    store.create("wal", "attempt", OWNER, "hash")
    with store._db("wal") as db:
        db.execute("BEGIN")
        db.execute("SELECT seq FROM attempts").fetchone()
        store.append("wal", "attempt", "fixture/after_crash", {"message": "x" * 6000})
        os._exit(74)


def readonly_abandoned_wal(root):
    run_child(mp.get_context("spawn"), leave_recoverable_wal, (str(root),), 74)
    store = RecordStore(root)
    db = root / "wal" / "records.sqlite3"
    wal = db.with_name(db.name + "-wal")
    assert wal.stat().st_size > 0
    before = (db.read_bytes(), wal.read_bytes())
    page = store.events("wal", "attempt", types=["fixture/after_crash"], max_bytes=4096)
    ref = page["items"][0]["payload"]["artifact_id"]
    result = store.read_artifact("wal", "attempt", ref)
    assert len(json.loads(base64.b64decode(result["data_base64"]))["message"]) == 6000
    assert (db.read_bytes(), wal.read_bytes()) == before, "GET checkpointed a durable WAL"


if __name__ == "__main__":
    mp.freeze_support()
    with TemporaryDirectory(prefix="scout-record-index-") as tmp, patch.dict(
            os.environ, {"MINO_SCOUT_HOME": str(Path(tmp) / "prod"), "MINO_SCOUT_DEV_HOME": str(Path(tmp) / "dev")}):
        root = Path(tmp)
        crash_and_race(root / "crash")
        legacy_and_rebuild(root / "legacy")
        indexed_pages(root / "index")
        readonly_events(root / "events")
        readonly_abandoned_wal(root / "wal")
    print("OK: durable outbox crash windows, concurrent ACK, legacy worker/rebuild, bounded cursor and read-only virtual evidence")
