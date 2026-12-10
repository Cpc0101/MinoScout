"""Durable corrupted-shard isolation, fresh Android recovery and desktop spawn handoff."""
from __future__ import annotations

import multiprocessing
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.platform.android.device_activity import DeviceActivity
from mino_scout.runtime.records import RecordStore
from mino_scout.platform.web import web_v5


def shards(root):
    store = RecordStore(root)
    store.create("good", "one", {"owner_user_id": "fixture"}, "digest")
    broken = root / "bad" / "records.sqlite3"
    broken.parent.mkdir()
    broken.write_bytes(b"not a sqlite file")
    reopened = RecordStore(root)
    assert [s["task_id"] for s in reopened.pending_page(owner="fixture")[0]] == ["good"]
    reopened.recover()
    assert reopened.status("good", "one")["state"] == "interrupted"
    assert broken.read_bytes() == b"not a sqlite file"
    barrier = threading.Barrier(32)
    def write(i):
        shard = RecordStore(root)
        barrier.wait(5)
        shard.create(f"task-{i}", "one", {"owner_user_id": "fixture"}, "digest")
    with ThreadPoolExecutor(32) as pool:
        list(pool.map(write, range(32)))
    pending = reopened.pending_page(limit=64, owner="fixture")[0]
    assert {s["task_id"] for s in pending} == {"good"} | {f"task-{i}" for i in range(32)}


def android():
    claims = DeviceActivity()
    old = claims.claim("usb")
    old.caller_finished(isolated=True)
    while_active = claims.claim("usb", observation=True)
    assert while_active and not while_active.can_recover
    old.worker_finished()
    while_active.worker_finished(observed=True)
    while_active.caller_finished()
    assert claims.claim("usb") is None
    fresh = claims.claim("usb", observation=True)
    assert fresh.can_recover
    fresh.worker_finished(observed=True)
    fresh.caller_finished()
    script = claims.claim("usb")
    uncertain = [False, True]
    script.settle(isolated=True, stopped=True, backend_state=lambda: uncertain)
    shot = claims.claim("usb", observation=True)
    shot.worker_finished(observed=True)
    shot.caller_finished()
    assert claims.claim("usb") is None
    hierarchy = claims.claim("usb", observation=True)
    uncertain[1] = False
    hierarchy.worker_finished(observed=True)
    hierarchy.caller_finished()
    assert claims.claim("usb") is not None


def adopt(identity, sender):
    from mino_scout.executors.desktop import DesktopRuntime
    worker = DesktopRuntime()
    worker.adopt_worker_identity(identity)
    sender.send((worker._generation, worker._observe_before_write, worker._observations, worker._targets))
    sender.close()
    worker.shutdown()


def desktop():
    from mino_scout.executors.desktop import DesktopRuntime
    parent = DesktopRuntime()
    try:
        parent._change_generation("macos:ready")
        parent._targets["old"] = {}
        parent._observations["old"] = {}
        parent._observe_before_write.add("app-a")
        with patch.object(parent, "state", return_value={"state": "ready"}):
            identity = parent.worker_identity()
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(False)
        child = ctx.Process(target=adopt, args=(identity, writer))
        child.start()
        writer.close()
        try:
            assert reader.poll(8) and reader.recv() == (parent._generation, {"app-a"}, {}, {})
        finally:
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join(5)
            reader.close()
        assert child.exitcode == 0
        parent.retire_worker(uncertain=True)
        assert "" in parent._observe_before_write and parent._generation != identity[3]
    finally:
        parent.shutdown()


def memory():
    gib = 1024**3
    with patch.object(web_v5, "_available_memory") as metric:
        pool = web_v5.WebV5Runtime(lanes=4)
        metric.return_value = 5 * gib
        assert pool.claim_external_state("one") == "created"
        metric.return_value -= gib
        assert pool.capacity()["lanes_free"] == 3
        metric.return_value = gib
        assert pool.capacity()["lanes_free"] == 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        shards(Path(directory))
    android()
    desktop()
    memory()
    print("PASS: 32 writers and corrupt shard recovery, stopped+observed serial recovery, desktop spawn generation, incremental Web reservations")
