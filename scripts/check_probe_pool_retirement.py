"""Offline smoke: block real discovery workers without touching real devices."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.transport.node import NodeTransport


def phone(sn: str) -> P.DeviceManifest:
    return P.DeviceManifest(sn=sn, platform="ios", channels={"ios": "connected"})


async def main() -> None:
    loop = asyncio.get_running_loop()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    workers: list[threading.Thread] = []
    lock = threading.Lock()
    frames: list[P.Heartbeat] = []
    loop_errors = []
    loop.set_exception_handler(lambda _, ctx: loop_errors.append(ctx))

    def discover():
        with lock:
            index = len(workers)
            workers.append(threading.current_thread())
        if index < len(entered):
            entered[index].set()
            if not release[index].wait(10):
                raise AssertionError("fixture probe release timed out")
            if index == 1:
                raise OSError("late probe failure")
            return [phone("stale")]
        return [phone("fresh")]

    core = SimpleNamespace(
        discover_devices=discover,
        ensure_adb_keyboard_drift_check=lambda _: [],
    )
    with patch("mino_scout.config.resolve_runtime", return_value=("unused", "unused")):
        transport = NodeTransport(core, nexus_url="unused", token="unused")

    async def send(heartbeat):
        frames.append(heartbeat)

    async def emit(*_):
        pass

    transport._seen_register = True
    transport._ws = object()
    transport._last_devices = {"cached": phone("cached")}
    transport._next_full_sync_at = float("inf")
    transport._keep_power = lambda: None
    transport._connection = lambda *a, **kw: None
    transport._heartbeat_payload = lambda devices, device_delta=None: P.Heartbeat(
        node_id="fixture", uptime_sec=0, executors=[], device_delta=device_delta,
    )
    transport._send_heartbeat = send
    transport._emit_device_delta = emit
    transport._device_probe_timeout = lambda: 0.1
    transport._device_probe_watchdog = lambda: 0.0  # age is irrelevant after the wait ends
    pool = transport._device_pool

    async def tick():
        await asyncio.wait_for(transport._tick_heartbeat(), timeout=1.0)

    async def complete_probe(probe):
        done, _ = await asyncio.wait({probe}, timeout=1.0)
        assert probe in done

    try:
        with patch("mino_scout.tools.update.stale_process.ensure_process_matches_app_layer", return_value=False):
            await tick()
            first = transport._device_refresh_task
            assert first is not None and await asyncio.to_thread(entered[0].wait, 1)
            await asyncio.wait_for(first, timeout=1.0)
            original = transport._device_probe_inflight
            assert original is not None and not original.done()

            await tick()
            second = transport._device_refresh_task
            assert second is not None and await asyncio.to_thread(entered[1].wait, 1)
            await asyncio.wait_for(second, timeout=1.0)
            spare = transport._device_probe_inflight
            assert spare is not None and not spare.done()

            for _ in range(20):
                await tick()
                assert transport._device_refresh_task is None, "submitted another probe while full"
            assert transport._device_pool is pool
            assert len(workers) == len(set(workers)) == 2
            assert len(frames) == 22 and all(not frame.device_delta for frame in frames)
            assert set(transport._last_devices) == {"cached"}

            release[0].set()
            await complete_probe(original)
            assert transport._device_probe_inflight is spare, "old probe cleared the newer slot"
            assert set(transport._last_devices) == {"cached"}, "published stale discovery"
            await tick()
            await asyncio.wait_for(transport._device_refresh_task, timeout=1.0)
            assert set(transport._last_devices) == {"fresh"}
            assert any(d.sn == "fresh" for d in frames[-1].device_delta)
            assert len(workers) == 3 and len(set(workers)) == 2
            assert not spare.done()

            release[1].set()
            await complete_probe(spare)
            assert transport._overdue_device_probe is None
            del spare  # No waiter should have to retrieve the late exception.
            await tick()
            await asyncio.wait_for(transport._device_refresh_task, timeout=1.0)
            assert len(workers) == 4 and len(set(workers)) == 2
            assert not loop_errors, loop_errors
    finally:
        for event in release:
            event.set()
        await transport._cancel_device_refresh()
        transport._device_pool.shutdown(wait=True, cancel_futures=True)
        if pool is not transport._device_pool:
            pool.shutdown(wait=True, cancel_futures=True)
        transport._execution_pool.shutdown(wait=True, cancel_futures=True)
    print("OK: 20 saturated heartbeats, two probe threads, late results discarded, discovery recovered")


if __name__ == "__main__":
    asyncio.run(main())
