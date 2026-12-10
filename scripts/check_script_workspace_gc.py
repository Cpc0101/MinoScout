"""Offline fail-closed fixtures for owned script-source scratch GC."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime.records import RecordStore
from mino_scout.runtime import script_workspace as gc


OWNER = "gc-fixture-owner"


def stopped_proof():
    pid = 2_147_483_000
    proof = {"contract": "worker_process_tree.v1", "worker_pid": pid,
             "processes": [{"pid": pid, "created_at": time.time() - 100}],
             "process_group": None, "inspection_complete": True,
             "process_tree_stopped": True, "observed_at": time.time()}
    if os.name == "nt":
        proof["windows_job_stopped"] = True
    return proof


def attempt(store, task, *, isolated=False, unknown=False, active_write=False, pending=False, workspace=False):
    store_id = store.admission_store_id(task)
    metadata = {"owner_user_id": OWNER, "record_store_id": store_id, "platform": "api",
                "execution_started": "no", "execution_stopped": True,
                "worker_process_stop": stopped_proof()}
    if unknown:
        metadata["first_unknown_write"] = {"action_seq": 7}
    store.create(task, "attempt", metadata, "payload")
    assert store.start(task, "attempt")
    if active_write:
        store.append(task, "attempt", "tool/call", {"action_seq": 7, "effect_class": "write"})
    lease = gc.ScriptWorkspace.create(store, task, "attempt", OWNER) if workspace else None
    summary = store._finish(task, "attempt", {
        "status": "pass", "execution_started": "no", "execution_stopped": True,
        "resource_isolated": isolated,
    })
    if not pending:
        store.acknowledge(task, "attempt", summary["summary_version"])
    return store_id, lease


def orphan(lease):
    marker_path = lease.path / "manifest.json"
    marker = json.loads(marker_path.read_text())
    marker["created_at"] = time.time() - gc.TTL_SECONDS - 10
    marker["expires_at"] = marker["created_at"] + marker["ttl_seconds"]
    marker_path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")))
    fd, lease._fd = lease._fd, None
    gc._unlock_close(fd)
    return lease.path


def hold_lock(path, ready, release):
    fd = gc._lock_fd(Path(path) / gc._LOCK, create=False, blocking=True)
    ready.set()
    release.wait(10)
    gc._unlock_close(fd)


def main():
    with TemporaryDirectory(prefix="mino-script-gc-") as temporary:
        base = Path(temporary)
        store = RecordStore(base / "execution")

        # A terminal, acknowledged, isolated-free record authorizes deletion.
        _, lease = attempt(store, "terminal-ok", workspace=True)
        approved = orphan(lease)
        assert gc.collect(store, OWNER) == [approved.name]
        assert not approved.exists()

        # A live OS lock is authoritative even when the record looks terminal.
        _, live = attempt(store, "live-lock", workspace=True)
        marker_path = live.path / "manifest.json"
        marker = json.loads(marker_path.read_text())
        marker["created_at"] = time.time() - gc.TTL_SECONDS - 10
        marker["expires_at"] = marker["created_at"] + marker["ttl_seconds"]
        marker_path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")))
        assert gc.collect(store, OWNER) == []
        marker_path.write_text(json.dumps(live.marker, sort_keys=True, separators=(",", ":")))
        live.cleanup()

        active_id = store.admission_store_id("active-attempt")
        store.create("active-attempt", "attempt", {
            "owner_user_id": OWNER, "record_store_id": active_id, "execution_started": "no",
            "execution_stopped": True, "worker_process_stop": stopped_proof()}, "active")
        assert store.start("active-attempt", "attempt")
        active_summary = store.status("active-attempt", "attempt")
        store.acknowledge("active-attempt", "attempt", active_summary["summary_version"])
        active_lease = gc.ScriptWorkspace.create(store, "active-attempt", "attempt", OWNER)
        active = orphan(active_lease)
        assert gc.collect(store, OWNER) == []
        assert active.is_dir()

        # Unknown writes, isolated resources and unacknowledged outbox rows fail closed.
        _, lease = attempt(store, "unknown", unknown=True, workspace=True)
        unknown = orphan(lease)
        _, lease = attempt(store, "active-write", active_write=True, workspace=True)
        active_write = orphan(lease)
        _, lease = attempt(store, "isolated", isolated=True, workspace=True)
        isolated = orphan(lease)
        _, lease = attempt(store, "pending", pending=True, workspace=True)
        pending = orphan(lease)
        assert gc.collect(store, OWNER) == []
        assert unknown.is_dir() and active_write.is_dir() and isolated.is_dir() and pending.is_dir()

        # A symlink anywhere in a candidate prevents recursive deletion.
        _, lease = attempt(store, "symlink", workspace=True)
        linked = orphan(lease)
        sentinel = base / "sentinel"
        sentinel.write_text("keep")
        try:
            (linked / "source-link").symlink_to(sentinel)
        except (OSError, NotImplementedError):
            pass
        else:
            assert gc.collect(store, OWNER) == []
            assert sentinel.read_text() == "keep"

        # Unknown marker versions and malformed SQLite shards remain untouched.
        _, lease = attempt(store, "old-marker", workspace=True)
        old_marker = orphan(lease)
        value = json.loads((old_marker / "manifest.json").read_text())
        value["version"] = gc.MANIFEST_VERSION - 1
        (old_marker / "manifest.json").write_text(json.dumps(value))

        bad_folder = store.root / "bad-db"
        bad_folder.mkdir()
        (bad_folder / "records.sqlite3").write_bytes(b"not sqlite")
        store_id = store.admission_store_id("terminal-ok")
        bad_root = gc.workspace_root(store)
        bad = bad_root / ("f" * 32)
        bad.mkdir()
        (bad / gc._LOCK).write_bytes(b"")
        created = time.time() - gc.TTL_SECONDS - 10
        marker = {"version": gc.MANIFEST_VERSION, "workspace_id": bad.name,
                  "task_id": "bad-db", "attempt_id": "attempt", "owner_user_id": OWNER,
                  "record_store_id": store_id, "created_at": created,
                  "ttl_seconds": gc.TTL_SECONDS, "expires_at": created + gc.TTL_SECONDS}
        (bad / gc._MARKER).write_text(json.dumps(marker))
        assert gc.collect(store, OWNER) == []
        assert old_marker.is_dir() and bad.is_dir()

        # The lock remains exclusive across a spawned process; a restart can reap the orphan.
        _, lease = attempt(store, "cross-process", workspace=True)
        cross = orphan(lease)
        ctx = mp.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=hold_lock, args=(str(cross), ready, release))
        process.start()
        try:
            assert ready.wait(10)
            assert gc.collect(store, OWNER) == []
        finally:
            release.set()
            process.join(10)
            assert process.exitcode == 0
        pending_before = store._pending_index.candidates(256, None)
        reopened = RecordStore(store.root)
        assert gc.collect(reopened, OWNER) == [cross.name]
        pending_after = reopened._pending_index.candidates(256, None)
        assert pending_after == pending_before and ("pending", "attempt") in pending_after
        assert not cross.exists()

        print(json.dumps({"ok": True, "fixtures": ["terminal_ok", "live_lock", "active_attempt", "unknown_write",
            "active_write", "resource_isolation", "outbox_pending", "symlink", "old_marker", "bad_db",
            "cross_process", "restart", "pending_index_unchanged"]}))


if __name__ == "__main__":
    main()
