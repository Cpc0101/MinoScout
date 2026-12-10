"""Offline ADB version and device snapshot smoke: no actual ADB subprocesses."""
from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout import core
from mino_scout.executors import adb_executor as adb
from mino_scout.server_comm.transport.node import changed_devices


HEADER = "List of devices attached\n"
ONLINE = HEADER + "real\tdevice usb:1-2 product:alpha beta model:Pixel_8 device:mock transport_id:8\n\n"


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now


def process(stdout="", rc=0):
    return SimpleNamespace(stdout=stdout, returncode=rc, stderr="")


def version_probe():
    clock = Clock()
    entered, release = threading.Event(), threading.Event()
    simultaneous = threading.Barrier(10)

    def run_version(cmd, **kwargs):
        assert cmd == ["adb", "version"] and kwargs["timeout"] == 3
        entered.set()
        assert release.wait(4)
        return process()

    def probe():
        simultaneous.wait(4)
        return adb.AdbExecutor().probe()

    with patch.object(adb, "time", clock), patch.object(adb, "_VERSION_PROBE_CACHE", None):
        with ThreadPoolExecutor(10) as workers, patch.object(subprocess, "run", side_effect=run_version) as run:
            futures = [workers.submit(probe) for _ in range(10)]
            try:
                assert entered.wait(4)
                clock.now += 2  # TTL starts when the shared subprocess finishes.
            finally:
                release.set()
            assert [f.result(4) for f in futures] == [(True, "")] * 10
            clock.now += 29
            assert adb.AdbExecutor().probe() == (True, "") and run.call_count == 1
        clock.now += 1
        with patch.object(subprocess, "run", side_effect=[
            subprocess.TimeoutExpired(["adb", "version"], 3), FileNotFoundError("adb"), process(),
        ]) as run:
            failed = adb.AdbExecutor().probe()
            assert not failed[0]
            clock.now += 2.9
            assert adb.AdbExecutor().probe() == failed and run.call_count == 1
            clock.now += .1
            assert adb.AdbExecutor().probe() == (False, "adb 不在 PATH") and run.call_count == 2
            clock.now += 3
            assert adb.AdbExecutor().probe() == (True, "") and run.call_count == 3


def manifests(rows):
    return [(row.sn, row.channels["adb"]) for row in rows]


def discover(stdout="", rc=0):
    with patch.object(subprocess, "run", return_value=process(stdout, rc)) as run:
        result = core._discover_adb_devices()
        assert run.call_args.args[0] == ["adb", "devices", "-l"]
        return result


def device_snapshots():
    clock = Clock()
    expected = [("real", "connected"), ("auth", "unauthorized"), ("down", "disconnected"),
                ("noperm", "disconnected")]
    sample = "* daemon started successfully\n" + ONLINE.rstrip("\n") + (
        "\nauth unauthorized transport_id:9\ndown offline transport_id:10\n"
        "noperm no permissions (permission info) usb:2-3 transport_id:11\n"
        "(no serial number) offline usb:2-4 transport_id:12\n\n"
    )
    with (
        patch.object(core, "time", clock),
        patch.object(core, "_ADB_LIST_SNAPSHOT", []),
        patch.object(core, "_ADB_LIST_SNAPSHOT_AT", None),
        patch.object(core, "_ADB_LIST_REQUEST", 0),
        patch.object(core, "_ADB_LIST_COMMITTED", 0),
    ):
        first = discover(sample)
        assert manifests(first) == expected and first[0].model == "Pixel_8"
        first[0].channels["adb"] = "disconnected"  # Snapshots cannot be changed by a consumer.
        clock.now = 12
        for broken in (
            HEADER,
            HEADER + "real\tdevice",
            HEADER + "only-serial\n",
            HEADER + "real\tdevice\npartial\toffl\n",
            HEADER + "real\tdevice transport_id:\n\n",
            HEADER + "real\tdevice transport_id:garbled\n\n",
            HEADER + "real\tdevice transport_id:8\n",
            HEADER + "(no serial number) offline transport_id:12\n",
            HEADER + "real\tdevice\nreal\toffline\n",
            "garbled List of devices attached\n\n",
        ):
            assert manifests(discover(broken)) == expected, broken
        with patch.object(subprocess, "run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "fixture")):
            assert manifests(core._discover_adb_devices()) == expected
        clock.now = 29.99
        stale = discover("", 1)
        assert manifests(stale) == expected
        assert core._ADB_LIST_SNAPSHOT_AT == 0
        clock.now = 30
        expired = discover("", 1)
        assert expired == []
        assert manifests(changed_devices({row.sn: row for row in stale}, expired)) == [
            (serial, "disconnected") for serial, _ in expected
        ]
        offline = discover(HEADER + "real\toffline transport_id:8\n\n")
        assert manifests(offline) == [("real", "disconnected")]
        clock.now = 31
        recovered = discover(ONLINE)
        assert core.serials_adb_just_connected({row.sn: row for row in offline}, recovered) == ["real"]
        assert manifests(changed_devices({}, recovered)) == [("real", "connected")]
        clock.now = 32
        assert not discover(HEADER + "\n")
        assert not discover(HEADER), "a genuine empty table must replace the older connected snapshot"

        entered, release = threading.Event(), threading.Event()

        def older(*_args, **_kwargs):
            entered.set()
            assert release.wait(4)
            return process(ONLINE)

        with ThreadPoolExecutor(1) as worker, patch.object(subprocess, "run", side_effect=older):
            previous = worker.submit(core._discover_adb_devices)
            try:
                assert entered.wait(4)
                # Same monotonic timestamp, different admission order.
                newer = discover(HEADER + "new\tdevice transport_id:20\n\n")
                assert manifests(newer) == [("new", "connected")]
            finally:
                release.set()
            assert manifests(previous.result(4)) == [("new", "connected")]
        assert manifests(discover("", 1)) == [("new", "connected")]


if __name__ == "__main__":
    version_probe()
    device_snapshots()
    print("OK: single-flight success/failure TTL, malformed enumeration, expiry, reconnect and late probe fence")
