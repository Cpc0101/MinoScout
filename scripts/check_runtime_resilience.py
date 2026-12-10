#!/usr/bin/env python3
"""Offline Scout lifecycle smoke; no network, devices, or installed services."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.core import ScoutCore
from mino_scout.platform.web.web_v5 import WebV5Runtime
from mino_scout.runtime.records import RecordStore
from mino_scout.schemas import EventStatus
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.script_records import ScriptRecords
from mino_scout.server_comm.transport.node import NodeTransport, _WAIT_WORKERS


def command(cap, **params):
    return P.Execute(run_id="", step_idx=-2, sn="", capability_id=cap, params=params)


def event(cap):
    return P.Envelope(type=P.MsgType.EXECUTE, msg_id=cap, ts="2026-12-09T00:00:00Z", payload=command(cap))


async def transport_isolation():
    release_wait, update_started, update_ready = (threading.Event() for _ in range(3))
    all_waits_started = threading.Event()
    count_lock = threading.Lock()
    wait_count = 0

    def execute(req):
        nonlocal wait_count
        if req.capability_id in {"record.wait", "debug.wait"}:
            with count_lock:
                wait_count += 1
                if wait_count == _WAIT_WORKERS:
                    all_waits_started.set()
            assert release_wait.wait(5)
        if req.capability_id == "node.update":
            update_started.set()
            assert update_ready.wait(5)
        return SimpleNamespace(executor_used="fixture", status=EventStatus.PASS, elapsed_ms=0,
            summary="ok", error="", attempts=[], raw_response={"_scout_shutdown": True}
            if req.capability_id == "node.update" else {})

    core = SimpleNamespace(execute=execute, _loaded_build={"build_id": "fixture"}, node_id="fixture",
                           binding_guard=SimpleNamespace(connection_generation="generation", process_generation="process"))
    with patch("mino_scout.config.resolve_runtime", return_value=("unused", "fixture")):
        transport = NodeTransport(core, nexus_url="unused", token="fixture")
    transport._ws = object()
    replies = []

    async def send(_mtype, payload, *, reply_to):
        replies.append((reply_to, payload))

    transport._send = send
    waiting = [asyncio.create_task(transport._on_execute(event("debug.wait"))) for _ in range(_WAIT_WORKERS)]
    update = None
    try:
        assert await asyncio.to_thread(all_waits_started.wait, 2)
        await asyncio.wait_for(transport._on_execute(event("record.wait")), 1)
        assert replies[-1][1].summary == "record_wait_busy" and wait_count == _WAIT_WORKERS
        await asyncio.wait_for(transport._on_execute(event("record.cancel")), 1)
        assert replies[-1][1].status is EventStatus.PASS
        assert replies[-1][1].extra["execution_identity"]["build"]["build_id"] == "fixture"
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "heartbeat worker available"), 1)
        update = asyncio.create_task(transport._on_execute(event("node.update")))
        assert await asyncio.to_thread(update_started.wait, 2)
        transport._ws = None
        update_ready.set()
        await asyncio.wait_for(update, 1)
        assert transport._stop.is_set() and not any(tag == "node.update" for tag, _ in replies)
    finally:
        release_wait.set()
        update_ready.set()
        await asyncio.gather(*waiting, *([update] if update is not None else []), return_exceptions=True)
        for pool in (transport._device_pool, transport._wait_pool, transport._control_pool, transport._execution_pool):
            pool.shutdown(wait=True, cancel_futures=True)


def core_lifecycle():
    core = ScoutCore({}, node_id="fixture")
    stage_entered, stage_release = threading.Event(), threading.Event()
    staging = {"operation_id": "fixed", "state": "installing"}

    def submit(*_, **__):
        stage_entered.set()
        assert stage_release.wait(5)
        return staging

    request = command("node.update", operation_id="fixed", release_tag="v1", build_id="v1")
    power = Mock()
    with patch("mino_scout.tools.keep_alive.power.get_guard", return_value=power), \
         patch("mino_scout.core._stop_playwright_hub", return_value=True), \
         patch("mino_scout.tools.update.fixed_update.read", return_value=None), \
         patch("mino_scout.tools.update.fixed_update.submit", side_effect=submit), \
         patch("mino_scout.plugins.tool_tasks.has_active", return_value=False):
        core._script_records = SimpleNamespace(lock=threading.RLock(), active=lambda: [], _admitting={}, close=Mock())
        try:
            assert core.enter_sleep()[0]
            for worker in threading.enumerate():
                if worker.name == "scout-sleep-browser":
                    worker.join(timeout=3)
            assert core.host_mode() == "asleep"
            blocked = core.execute(command("tap"))
            assert blocked.raw_response["execution"]["reason_code"] == "scout_asleep"
            assert core.enter_wake()[0] and core.host_mode() == "running"
            assert core._pw_shards[0].submit(lambda: "available").result(timeout=1) == "available"
            assert not core._script_records.close.called
            power.release.assert_called_once()
            power.acquire.assert_called_once()
            with ThreadPoolExecutor(max_workers=2) as pool:
                accepted = pool.submit(core.execute, request)
                assert stage_entered.wait(2)
                try:
                    assert pool.submit(core.host_mode).result(timeout=1) == "running"
                    busy = pool.submit(core.execute, request).result(timeout=1)
                    assert busy.raw_response["update"]["reason_code"] == "scout_updating"
                finally:
                    stage_release.set()
                assert accepted.result(timeout=2).raw_response["_scout_shutdown"] is True
        finally:
            core.shutdown()
            core._pool.shutdown(wait=True, cancel_futures=True)


def cancel_queued_web(root):
    pool = WebV5Runtime(lanes=1)
    store = RecordStore(root / "records")
    core = SimpleNamespace(node_id="fixture", _web_v5=pool,
                           binding_guard=SimpleNamespace(process_generation="fixture"))
    manager = ScriptRecords.__new__(ScriptRecords)
    manager.core, manager.store, manager.owner, manager.origin = core, store, "owner", "https://example.invalid"
    manager.lock, manager.jobs, manager._admitting, manager.closed = threading.RLock(), {}, {}, False
    payload = P.ScriptRun("task", "session", "C1", "webfixture", "web", "fixture.git",
                          task_id="task", attempt_id="attempt", owner_user_id="owner")
    req = replace(command("script.submit", **asdict(payload)), run_id="task", sn="webfixture", platform="web")
    scope = {key: req.params[key] for key in ("task_id", "session_id", "attempt_id", "owner_user_id")}
    assert pool.claim_external_state("occupied", run_id="other", kind="fixture") == "created"
    entered = threading.Event()
    claim = pool.claim_external_state

    def signal(*args, **kwargs):
        entered.set()
        return claim(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as executor, patch.object(pool, "claim_external_state", side_effect=signal):
        submission = executor.submit(manager.submit, req)
        try:
            assert entered.wait(2)
            assert manager.read("record.cancel", scope)["cancel_requested"]
            result = submission.result(timeout=2)
            assert result["sealed"] and result["status"] == "cancelled" and result["execution_started"] == "no"
            assert not result["resource_isolated"] and not manager.jobs
            assert pool.lane_index("occupied") == 0
        finally:
            pool.release_external("occupied")


def git_cache(root):
    bare_source = root / "source"
    bare_source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(bare_source), *args], stderr=subprocess.PIPE, timeout=10).decode().strip()

    git("init", "-q")
    (bare_source / "example.txt").write_text("fixture", encoding="utf-8")
    git("add", "example.txt")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    revision = git("rev-parse", "HEAD")
    checkout = """from pathlib import Path
from mino_scout.runtime.script_repo import checkout
import sys
directory, pinned = checkout(sys.argv[1], revision=sys.argv[2], destination=Path(sys.argv[3]))
assert pinned == sys.argv[2] and (directory / 'example.txt').read_text() == 'fixture'
"""
    command = [sys.executable, "-B", "-c", checkout, str(bare_source), revision]

    def worker(index):
        subprocess.run([*command, str(root / f"checkout-{index}")], check=True, timeout=15)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))
    bare_source.rename(root / "offline-source")
    worker(4)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="scout-resilience-") as tmp:
        root = Path(tmp)
        with patch.dict(os.environ, {"MINO_SCOUT_HOME": tmp, "MINO_SCOUT_DEV_HOME": tmp}):
            asyncio.run(transport_isolation())
            core_lifecycle()
            cancel_queued_web(root)
            git_cache(root)
    print("OK: wait capacity and cancel isolation; update handoff on disconnect; sleep/wake; queued cancel; concurrent Git cache")
