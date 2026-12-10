#!/usr/bin/env python3
"""Offline iOS route isolation and request receipts, without WDA or a device."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.platform.ios import wda_reach as W, wda_session as S
from mino_scout.runtime.request_guard import RequestGuard
from mino_scout.server_comm import protocol as P


def rejected(error, callback, *args, **kwargs):
    try:
        callback(*args, **kwargs)
    except error:
        return
    raise AssertionError(f"{callback.__name__} accepted invalid input")


def fake_psutil(process):
    names = ("Error", "NoSuchProcess", "TimeoutExpired", "CONN_LISTEN", "STATUS_ZOMBIE")
    return SimpleNamespace(Process=process, **{name: getattr(W.psutil, name) for name in names})



def cross_process_lease(root):
    source = """import os, sys
from pathlib import Path
from unittest.mock import patch
from mino_scout.platform.ios import wda_reach as W
with patch.object(W.socket, "socket"):
    fd = W._reserve_port(Path(sys.argv[1]), 18100)
    print("held" if fd is not None else "busy", flush=True)
    if fd is not None:
        sys.stdin.read(1)
        os.close(fd)
"""
    cmd = [sys.executable, "-B", "-c", source, str(root)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:
        assert owner.stdout.readline().strip() == "held"
        other = subprocess.run(cmd, input="x", capture_output=True, text=True, check=True, timeout=5)
        assert other.stdout.strip() == "busy"
        owner.stdin.write("x")
        owner.stdin.flush()
        assert owner.wait(timeout=5) == 0
    assert subprocess.run(cmd, input="x", capture_output=True, text=True, check=True, timeout=5).stdout.strip() == "held"


class Proxy:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.up = True
        self.pid = 910000 + int(argv[-1].split(":", 1)[0])
        self.stdin = io.BytesIO()

    def poll(self):
        return None if self.up else 0

    def terminate(self):
        self.up = False

    def wait(self, timeout):
        assert not self.up


def isolated_routes(root):
    a, b = "deadbeee-0001", "deadbeee-0002"
    # A genuine cross-process lease check is run separately; isolate hardware
    # discovery, liveness and socket probes from the workstation in this smoke.
    native_process = W.psutil.Process

    def identity(pid):
        if pid == os.getpid():
            return native_process(pid)
        return SimpleNamespace(create_time=time.time,
                               uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()))

    def fake_start(argv, fd, *, gated):
        proxy = Proxy(argv)
        if gated:
            port = int(argv[-1].split(":", 1)[0])
            pending = W._read_lease(root, port)
            assert pending.parent_pid == os.getpid() and pending.child_pid == 0
            assert pending.udid_hash == W._device_hash(argv[2])

            class Gate(io.BytesIO):
                def write(self, value):
                    receipt = W._read_lease(root, port)
                    assert receipt.child_pid == proxy.pid and receipt.child_start >= receipt.parent_start
                    assert value == b"ready\n"
                    return super().write(value)

            proxy.stdin = Gate()
        return proxy

    with patch.object(W, "_port_lock_dir", return_value=root), \
         patch.object(W, "_forward_ports", side_effect=lambda _: iter([18100, 18101])), \
         patch.object(W, "_start_proxy", side_effect=fake_start), \
         patch.object(W, "psutil", fake_psutil(identity)), \
         patch.object(W.socket, "socket"), \
         patch.object(W, "_listening", side_effect=lambda forward: forward.process.up), \
         patch.object(W, "_WDA_OPENER", Mock()) as opener:
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                one, two = list(pool.map(W.ensure_iproxy, [a, b]))
            assert one.url != two.url and one.forward.process.argv[2] == a and two.forward.process.argv[2] == b
            assert W.ensure_iproxy(a).forward is one.forward
            assert "-s" in one.forward.process.argv and "127.0.0.1" in one.forward.process.argv

            @contextmanager
            def open_response(_req, timeout):
                yield SimpleNamespace(read=lambda: b'{}')

            opener.open.side_effect = open_response
            old = S.WdaClient(a, one)
            with W.request_route(one, urllib.request.Request(one.url + "/status"), timeout=1):
                W.stop_iproxy()
                assert one.forward.process.up, "port released while a device request held the lease"
                if os.name == "posix":
                    assert W._marker(root, one.forward.port).is_file()
            assert not one.forward.process.up and not two.forward.process.up
            assert not list(root.glob("*.lease.json"))
            # A new device can reuse the returned port but a stale client for
            # the old device must never reach it.
            replacement = W.ensure_iproxy(b)
            assert replacement.url == one.url or replacement.url == two.url
            before = opener.open.call_count
            rejected(S.WdaError, old._json, "POST", "/session/old/wda/tap", {})
            assert opener.open.call_count == before
            replacement.forward.last_used = W.time.monotonic() - W._FORWARD_IDLE_SEC - 1
            W.reap_iproxy()
            assert not replacement.forward.process.up and not W._FORWARDS
            assert not list(root.glob("*.lease.json"))
        finally:
            W.stop_iproxy()

    with patch.dict(W.os.environ, {"MINO_WDA_URL": "http://127.0.0.1:8100"}, clear=False), \
         patch("mino_scout.config.load_config", return_value={}), \
         patch.object(W, "refresh_link_tunnel", return_value=None), \
         patch.object(W, "usbmux_udids", return_value=set()), \
         patch.object(W, "probe_url", return_value=True) as probe:
        rejected(RuntimeError, W.resolve_wda_route, {"udid": a, "hardware_udid": a})
        rejected(RuntimeError, W.resolve_wda_route, {
            "udid": a, "hardware_udid": a, "tunnel_ip": "fd00::1234", "inventory_stale": True,
        })
        probe.assert_not_called()
    with patch("mino_scout.config.load_config", return_value={"wda_urls": {
            a: "http://127.0.0.1:8100", b: "http://127.0.0.1:8100/"}}):
        rejected(ValueError, W.configured_url, a, a)


def _wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, "fixture deadline"
        time.sleep(.015)


def crash_gate_and_orphan(root):
    """Use the real gate and inherited lock with a Python stand-in, never iproxy."""
    if os.name != "posix":
        return
    port = 18114
    udid = "deadbeee-0001"
    parent_source = r"""
import os,sys,time
from pathlib import Path
from unittest.mock import patch
from mino_scout.platform.ios import wda_reach as W
from dataclasses import replace
root, port, armed = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == "armed"
with patch.object(W.socket, "socket"):
    fd = W._reserve_port(root, port)
    parent = W.psutil.Process(os.getpid())
    lease = W._Lease(1, os.getuid(), W._device_hash("deadbeee-0001"), port, 8100, parent.pid, parent.create_time())
    W._write_lease(root, lease)
    target = "import sys,time; from pathlib import Path; Path(sys.argv[1]).write_text('reached'); time.sleep(15)"
    child = W._start_proxy([sys.executable, "-B", "-c", target, str(root / "child-ran")], fd, gated=True)
    if armed:
        live = W.psutil.Process(child.pid)
        W._write_lease(root, replace(lease, child_pid=child.pid, child_start=live.create_time()))
        child.stdin.write(b"ready" + bytes((10,)))
        child.stdin.close()
    print(child.pid, flush=True)
    sys.stdin.read()
"""
    cmd = [sys.executable, "-B", "-c", parent_source, str(root), str(port)]
    with subprocess.Popen([*cmd, "unarmed"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as parent:
        unarmed_pid = int(parent.stdout.readline())
        assert not (root / "child-ran").exists()
        assert W._read_lease(root, port).child_pid == 0
        parent.kill()
        parent.wait(timeout=5)
        with patch.object(W.socket, "socket"):
            def unarmed_released():
                fd = W._reserve_port(root, port)
                if fd is None:
                    return False
                os.close(fd)
                return True
            _wait_until(unarmed_released)
        assert not (root / "child-ran").exists(), "a child started before its identity was committed"

    with subprocess.Popen([*cmd, "armed"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as parent:
        pid = int(parent.stdout.readline())
        assert pid != unarmed_pid
        live = W.psutil.Process(pid)
        _wait_until(lambda: (root / "child-ran").is_file())
        lease = W._read_lease(root, port)
        assert lease.child_pid == pid and lease.child_start == live.create_time()
        assert udid not in W._marker(root, port).read_text()
        original_process = W.psutil.Process
        effects = []
        expected_cmd = ["iproxy", "-u", udid, "-s", "127.0.0.1", "-l", f"{port}:8100"]
        release_terminate, entered_terminate = threading.Event(), threading.Event()

        def terminate():
            effects.append("TERM")
            entered_terminate.set()
            assert release_terminate.wait(4)
            live.terminate()

        process = SimpleNamespace(create_time=live.create_time, uids=live.uids, is_running=live.is_running,
                                  status=live.status, wait=live.wait, terminate=terminate,
                                  cmdline=lambda: expected_cmd, exe=lambda: "/offline/iproxy",
                                  net_connections=lambda **_: [SimpleNamespace(status=W.psutil.CONN_LISTEN,
                                                                                laddr=("127.0.0.1", port))])

        def identity(target):
            if target == pid:
                return process
            return original_process(target)

        with patch.object(W, "psutil", fake_psutil(identity)), patch.object(W.socket, "socket"):
            try:
                assert W._reserve_port(root, port) is None
                assert W._reap_orphan(root, port) is None and not effects
                parent.kill()
                parent.wait(timeout=5)
                assert W._reap_orphan(root, port, udid_hash=W._device_hash("deadbeee-0002")) is None and not effects
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(W._reap_orphan, root, port, udid_hash=W._device_hash(udid), device_port=8100)
                    try:
                        assert entered_terminate.wait(3)
                        assert pool.submit(W._reap_orphan, root, port).result(2) is None
                        assert effects == ["TERM"]
                    finally:
                        release_terminate.set()
                    fd = first.result(6)
                assert fd is not None and not W._marker(root, port).exists()
                os.close(fd)
                fd = W._reserve_port(root, port)
                assert fd is not None
                os.close(fd)
            finally:
                if live.is_running() and live.status() != W.psutil.STATUS_ZOMBIE:
                    live.terminate()


def orphan_refusal_and_bind(root):
    if os.name != "posix":
        return
    port, udid = 18119, "deadbeee-1000"
    owner = os.getuid()
    lease = W._Lease(1, owner, W._device_hash(udid), port, 8100, 950000, 10.0, 950001, 20.0)
    cmdline = ["iproxy", "-u", udid, "-s", "127.0.0.1", "-l", f"{port}:8100"]

    def check(*, parent_reused=False, **overrides):
        process = Mock(create_time=Mock(return_value=lease.child_start),
                       uids=Mock(return_value=SimpleNamespace(real=owner, effective=owner)), exe=Mock(return_value="/offline/iproxy"),
                       cmdline=Mock(return_value=cmdline), is_running=Mock(return_value=True),
                       net_connections=Mock(return_value=[SimpleNamespace(status=W.psutil.CONN_LISTEN,
                                                                          laddr=("127.0.0.1", port))]))
        for key, value in overrides.items():
            getattr(process, key).return_value = value

        def identity(pid):
            if pid == lease.parent_pid:
                if parent_reused:
                    return SimpleNamespace(create_time=lambda: 21.0)
                raise W.psutil.NoSuchProcess(pid)
            assert pid == lease.child_pid
            return process

        with patch.object(W, "psutil", fake_psutil(identity)):
            assert W._reap_orphan(root, port) is None
        process.terminate.assert_not_called()
        assert W._read_lease(root, port) == lease

    W._write_lease(root, lease)
    check(parent_reused=True)
    check(create_time=22.0)                        # Recycled child PID.
    check(uids=SimpleNamespace(real=owner, effective=owner + 1))
    check(exe="/offline/unrelated-executable")
    check(cmdline=[*cmdline[:-1], f"{port}:9999"])
    check(cmdline=[*cmdline[:2], "deadbeee-2000", *cmdline[3:]])
    check(cmdline=[*cmdline[:4], "0.0.0.0", *cmdline[5:]])
    check(net_connections=[])
    marker = W._marker(root, port)
    with patch.object(W, "time", SimpleNamespace(time=lambda: marker.stat().st_mtime + W._ORPHAN_AGE_SEC + 1)):
        assert W._read_lease(root, port) is None
    with patch.object(W, "_orphan", side_effect=AssertionError("wrong UDID reached PID check")):
        assert W._reap_orphan(root, port, udid_hash=W._device_hash("deadbeee-2000")) is None

    # Termination alone is not admission: a non-Scout listener can concurrently
    # take the port, so its failed bind must retain the marker and never reuse it.
    gone = Mock()
    gone.is_running.return_value = False
    with patch.object(W, "_orphan", return_value=gone), patch.object(W, "_ORPHAN_DEADLINE_SEC", .03), \
         patch.object(W.socket, "socket") as fake_socket:
        fake_socket.return_value.__enter__.return_value.bind.side_effect = OSError(errno.EADDRINUSE, "other listener")
        assert W._reap_orphan(root, port) is None
        gone.terminate.assert_called_once()
        assert W._read_lease(root, port) == lease
        assert W._reserve_port(root, port) is None
    marker.unlink()



def inventory_frequency_and_identity():
    now = [100.0]
    enter, release = threading.Event(), threading.Event()
    fetches, details = [], []
    uid = "deadbeee-7001"

    def row(core, hardware=uid, *, address=""):
        return {"identifier": core, "hardwareProperties": {"udid": hardware}, "deviceProperties": {"name": core},
                "connectionProperties": {"pairingState": "paired", "transportType": "wired", "tunnelIPAddress": address}}

    inventory = [row("core-one"), row("core-two", "deadbeee-7002")]
    mode = ["pause"]
    detail_rows = {"core-one": row("core-one", address="fd00::12")}
    def run(argv, **kwargs):
        if argv[2:4] == ["list", "devices"]:
            fetches.append(tuple(argv))
            if mode[0] == "pause":
                enter.set()
                assert release.wait(4)
            if mode[0] == "failure":
                return SimpleNamespace(returncode=0, stdout=json.dumps({"info": {"outcome": "failed"},
                    "result": {"devices": []}}))
            data = inventory if mode[0] != "malformed" else [{"oops": True}]
            return SimpleNamespace(returncode=0, stdout=json.dumps({"result": {"devices": data}}))
        core = argv[6]
        details.append(core)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"result": detail_rows[core]}))

    with patch.object(S, "_DEVICE_LIST_SNAPSHOT", []), patch.object(S, "_DEVICE_LIST_SNAPSHOT_AT", None), \
         patch.object(S, "_DEVICE_LIST_RETRY_AT", 0.0), patch.object(S, "_DEVICE_LIST_INFLIGHT", False), \
         patch.object(S, "time", SimpleNamespace(monotonic=lambda: now[0])), \
         patch.object(S, "_TUNNEL_CACHE", {}), patch.object(S, "_TUNNEL_FAILURES", {}), patch.object(S, "_TUNNEL_INFLIGHT", set()), \
         patch.object(S, "reap_iproxy"), patch.object(S.subprocess, "run", side_effect=run):
        with ThreadPoolExecutor(8) as pool:
            first = pool.submit(S.list_attached_devices, enrich=False)
            assert enter.wait(3)
            pending = [pool.submit(S.list_attached_devices, enrich=False) for _ in range(5)]
            # A slow first observation must not publish a false disconnected snapshot.
            time.sleep(.35)
            assert not any(work.done() for work in pending) and len(fetches) == 1
            release.set()
            first_rows = first.result(4)
            assert len(first_rows) == 2
            assert all(work.result(2) == first_rows for work in pending)
        mode[0] = "normal"
        assert len(S.list_attached_devices(enrich=False)) == 2
        assert len(fetches) == 1 and not details
        chosen = S.describe_device(uid)
        assert chosen["tunnel_ip"] == "fd00::12" and details == ["core-one"]
        assert S.describe_device("core-one") == chosen and len(details) == 1
        assert S.device_online("core-one") == (True, "connected") and len(details) == 1

        now[0] += S._DEVICE_LIST_FRESH_TTL_SEC + 1
        mode[0] = "malformed"
        stale = S.list_attached_devices()
        assert all(it["inventory_stale"] and not it["tunnel_ip"] for it in stale) and len(stale) == 2
        assert len(fetches) == 2 and details == ["core-one"]
        assert S.device_online("core-one") == (False, "ios_inventory_stale")
        assert len(fetches) == 2

        now[0] += S._DEVICE_LIST_ERROR_RETRY_SEC + 1
        mode[0] = "failure"
        stale = S.list_attached_devices(enrich=False)
        assert len(stale) == 2 and all(it["inventory_stale"] for it in stale), "a failed empty result replaced inventory"

        now[0] += S._DEVICE_LIST_ERROR_RETRY_SEC + 1
        mode[0] = "normal"
        inventory[:] = [row("core-one", "deadbeee-7003")]
        assert not S.describe_device("core-one")["tunnel_ip"], "tail was reused across physical-device identity"
        assert details == ["core-one", "core-one"]
        assert ("core-one", "deadbeee7003", "wired") in S._TUNNEL_FAILURES

        now[0] += S._DEVICE_LIST_STALE_TTL_SEC + 1
        inventory.clear()
        before = len(fetches)
        assert S.list_attached_devices(enrich=False) == [] and S.list_attached_devices(enrich=False) == []
        assert len(fetches) == before + 1, "authoritative empty list did not get cached"


def stale_session():
    route = W.WdaRoute("http://fixture.invalid")
    client = S.WdaClient("deadbeee-0001", route)
    client.session_id = "stale"
    calls = []

    @contextmanager
    def response(_route, req, *, timeout):
        path = req.full_url.removeprefix(route.url)
        calls.append(path)
        if path.startswith("/session/stale/"):
            raise urllib.error.HTTPError(req.full_url, 404, "stale", {}, io.BytesIO(b'{}'))
        data = b'{"value":{"sessionId":"new"}}' if path == "/session" else b'{}'
        yield SimpleNamespace(read=lambda: data)

    with patch.object(S, "request_route", side_effect=response):
        rejected(S.WdaError, client.tap_xy, 1, 2)
        assert calls == ["/session/stale/wda/tap"] and not client.session_id
        client.tap_xy(1, 2)
    assert calls == ["/session/stale/wda/tap", "/session", "/session/new/wda/tap"]


def request_receipts():
    clock = [0.0]
    guard = RequestGuard(ttl=2, clock=lambda: clock[0])
    probe = P.Execute(run_id="", step_idx=-1, sn="phone-a", capability_id="probe")
    observe = replace(probe, capability_id="screenshot")
    log = replace(probe, sn="", capability_id="node.log_tail")
    enter = threading.Barrier(3)

    def admit(req):
        enter.wait(timeout=3)
        return guard.begin(req)

    with ThreadPoolExecutor(max_workers=3) as pool:
        requests = [probe, replace(probe, sn="phone-b"), log]
        admissions = list(pool.map(admit, requests))
    assert [state for state, _ in admissions] == ["new"] * 3
    assert guard.begin(observe)[0] == "new"
    for req, (state, ticket) in zip(requests, admissions):
        assert state == "new" and guard.begin(req)[0] == "request_inflight"
        guard.finish(req, result("no"), ticket=ticket)
    assert guard.begin(replace(probe, capability_id="tap_xy"))[0] == "request_index_invalid"

    positive = P.Execute(run_id="run", step_idx=1, sn="phone-a", capability_id="tap_xy",
                         params={"sensitive_fixture": "discard-before-ttl"})
    for index in (0, -1, -2, -1700000000000000):
        for capability in ("tap_xy", "mobile_network_control", "network_conditions_set", "unknown_device_action"):
            rejected_index = replace(positive, step_idx=index, capability_id=capability)
            assert guard.begin(rejected_index)[0] == "request_index_invalid"
            assert guard.begin(rejected_index, numbered_auxiliary=True)[0] == "request_index_invalid"
            assert not guard.active("run")
    assert guard.begin(replace(positive, step_idx=-2, capability_id="node.stop"),
                       numbered_auxiliary=True)[0] == "request_index_invalid"
    state, ticket = guard.begin(positive)
    assert state == "new"
    assert guard.same_write_active(positive, ticket)
    assert guard.begin(replace(positive, step_idx=2))[0] == "request_inflight"
    guard.finish(positive, result("unknown"), ticket=ticket, seal=True, worker_done=False)
    clock[0] = 3
    guard.expire()
    assert guard.active("run") and guard.begin(positive)[0] == "cached"
    guard.finish(positive, result("yes"), ticket=ticket)
    proof = guard.stop_evidence("run", 1, "phone-a")
    assert proof["stop_confirmed"] and not proof["worker_active"]
    clock[0] = 6
    guard.expire()
    assert guard.begin(positive)[0] == "request_receipt_expired"
    assert guard.begin(replace(positive, params={}))[0] == "request_receipt_expired"
    assert guard.stop_evidence("run", 1, "phone-a") == proof
    assert ("run", 1, None) not in guard.requests and guard.owns("run", 1)
    assert guard.stopped("run")["state"] == "terminal"

    refresh = replace(probe, step_idx=-2)
    assert guard.begin(refresh)[0] == "request_index_invalid"
    _, old = guard.begin(refresh, numbered_auxiliary=True)
    guard.finish(refresh, result("no"), ticket=old, numbered_auxiliary=True)
    state, fresh = guard.begin(refresh, numbered_auxiliary=True)
    assert state == "new" and old is not fresh
    guard.finish(refresh, result("no"), ticket=old, numbered_auxiliary=True)
    assert guard.begin(refresh, numbered_auxiliary=True)[0] == "request_inflight"
    assert guard.begin(replace(refresh, sn="phone-b"), numbered_auxiliary=True)[0] == "request_key_conflict"
    guard.finish(refresh, result("no"), ticket=fresh, numbered_auxiliary=True)
    assert not guard.owns("", -2)
    assert not guard.stop_evidence("", -2, "phone-a")["stop_confirmed"]
    read = replace(probe, run_id="read", step_idx=1)
    state, ticket = guard.begin(read)
    assert state == "new"
    guard.finish(read, result("no"), ticket=ticket)
    assert not guard.stop_evidence("read", 1, "phone-a")["stop_confirmed"]


def core_numbered_admission():
    from mino_scout.core import ScoutCore, _event_from_execute
    from mino_scout.executors.base import make_event_result, now_iso

    core = ScoutCore({}, node_id="fixture")
    enter, release = threading.Event(), threading.Event()
    seen = []

    def execute(req):
        seen.append((req.step_idx, req.capability_id))
        if req.capability_id == "cancel_run":
            return core._dispatch_cancel(req)
        if req.capability_id == "tap_xy":
            enter.set()
            assert release.wait(3)
        return make_event_result(_event_from_execute(req), status=P.EventStatus.PASS,
            executor_used="fixture", started_at=now_iso(), elapsed_ms=0, summary="fixture",
            raw_response={"execution": {"execution_started": "yes" if req.capability_id == "tap_xy" else "no"}})

    positive = P.Execute(run_id="run", step_idx=1, sn="phone-a", capability_id="tap_xy", platform="ios")
    with patch.object(core, "_execute_body", side_effect=execute), \
         patch.object(core._web_v5, "close", return_value=True) as close, \
         patch("mino_scout.executors.desktop.get_desktop_runtime"), \
         patch("mino_scout.core._stop_playwright_hub", return_value=True), \
         ThreadPoolExecutor(max_workers=1) as caller:
        try:
            blocked = core.execute(replace(positive, step_idx=-2))
            assert blocked.raw_response["execution"] == {
                "execution_started": "no", "phase": "admission", "reason_code": "request_index_invalid"}
            assert not seen
            worker = caller.submit(core.execute, positive)
            assert enter.wait(2) and core._requests.active("run")
            probe = replace(positive, step_idx=-2, capability_id="probe")
            assert core.execute(probe).status is P.EventStatus.PASS
            bad_proof = replace(probe, step_idx=-3, capability_id="write_stop_status", params={
                "action_ref": {"run_id": "run", "step_idx": -2},
                "scout_process_generation": core.binding_guard.process_generation,
            })
            assert core.execute(bad_proof).raw_response["stop_evidence"]["stop_confirmed"] is False
            assert core.execute(replace(bad_proof, step_idx=-1)).raw_response["execution"]["reason_code"] == "request_index_invalid"
            cancel = core.execute(replace(positive, step_idx=-4, capability_id="cancel_run"))
            assert cancel.status is P.EventStatus.PASS and core._requests.active("run")
            close.assert_not_called()
            for step, capability in ((-5, "tap_xy"), (2, "tap_xy"), (3, "mobile_network_control")):
                result_ = core.execute(replace(positive, step_idx=step, capability_id=capability))
                assert result_.status is P.EventStatus.BLOCKED
                assert result_.raw_response["execution"]["execution_started"] == "no"
            assert seen == [(1, "tap_xy"), (-2, "probe"), (-4, "cancel_run")]
            release.set()
            assert worker.result(timeout=2).status is P.EventStatus.PASS
        finally:
            release.set()
            core.shutdown()


def result(boundary):
    return SimpleNamespace(status="pass", raw_response={"execution": {"execution_started": boundary}})


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="scout-ios-isolation-") as temp:
        root = Path(temp)
        cross_process_lease(root)
        isolated_routes(root)
        crash_gate_and_orphan(root)
        orphan_refusal_and_bind(root)
    inventory_frequency_and_identity()
    stale_session()
    request_receipts()
    core_numbered_admission()
    print("PASS: iOS scope and orphan port fencing, real crash gate/inherited lock, concurrent janitor, and write receipt isolation")
