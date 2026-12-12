#!/usr/bin/env python3
"""Offline wire compatibility and managed update/restart handoff contracts."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout import service
from mino_scout.runtime.platform_contract import PlatformContractError, runtime_capabilities_contract
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.transport.node import NodeTransport
from mino_scout.tools.keep_alive import supervisor as S
from mino_scout.tools.update import fixed_update as F, reexec_spawn as R


def rejected(error, callback, *args, **kwargs):
    try:
        callback(*args, **kwargs)
    except error:
        return
    raise AssertionError(f"{callback.__name__} accepted invalid input")


async def wire():
    register = P.Envelope(P.MsgType.REGISTER, "fixture", "2026-12-10T00:00:00Z",
                          P.Register("node", "fixture", "", "0"))
    legacy = P.dumps(register)
    assert P.dumps(P.loads(legacy)) == legacy
    for v in (None, True, "2", 2.0, 1, 3):
        rejected(P.UnsupportedProtocolVersion, P.loads, {**legacy, "v": v})
        rejected(P.UnsupportedProtocolVersion, P.loads, {**legacy, "payload": {**legacy["payload"], "protocol_version": v}})
    rejected(P.UnsupportedProtocolVersion, P.loads, {k: v for k, v in legacy.items() if k != "v"})
    rejected(P.UnsupportedProtocolVersion, P.loads, {**legacy, "payload": {
        k: v for k, v in legacy["payload"].items() if k != "protocol_version"}})
    rejected(P.UnknownMessageType, P.loads, {**legacy, "type": "UNKNOWN_EXTENSION"})
    reply = P.dumps(P.Envelope(P.MsgType.REGISTERED, "reply", register.ts, P.Registered(True, "0"),
                               reply_to="fixture"))
    assert P.loads(reply).payload.protocol_version == P.PROTOCOL_VERSION
    transport = object.__new__(NodeTransport)
    transport._ws = SimpleNamespace(close=AsyncMock())
    waiter = asyncio.get_running_loop().create_future()
    transport._waiters = {"fixture": waiter}
    try:
        await transport._on_frame(json.dumps({**reply, "payload": {**reply["payload"], "protocol_version": True}}))
    except P.UnsupportedProtocolVersion:
        pass
    else:
        raise AssertionError("Scout accepted mismatched REGISTERED")
    transport._ws.close.assert_awaited_once_with(code=1008, reason="protocol_version_unsupported")
    assert isinstance(waiter.exception(), P.UnsupportedProtocolVersion)

    def capabilities(web, api, combo):
        return [
            {"id": "web.capabilities", "executor": "playwright", "platform": "web", "contract_version": 1, "features": web},
            {"id": "api.testing", "executor": "api", "platform": "api", "contract_version": 1, "features": api},
            {"id": "input_text", "executor": "playwright", "platform": "web", "contract_version": 2,
             "supported_combinations": [combo]},
        ]

    web = list(P.WEB_CAPABILITIES_V1_REQUIRED)
    api = list(P.API_TESTING_FEATURES_V1_REQUIRED)
    combo = {"target_mode": "node", "write_modes": ["replace"]}
    runtime_capabilities_contract(capabilities(web, api, combo), system="mac")
    runtime_capabilities_contract(capabilities([*web, "later_feature"], ["later_api", *reversed(api)],
                                               {**combo, "extension": {"revision": 2}}), system="mac")
    for rows in (capabilities(web[1:], api, combo), capabilities(web, api + [api[0]], combo),
                 capabilities(web, [k for k in api if k != "no_ui"], combo),
                 capabilities(web, api, {**combo, "write_modes": ["append"]})):
        rejected(PlatformContractError, runtime_capabilities_contract, rows, system="mac")


def handoff(root):
    linux = S.Supervisor("systemd_user")
    mac = S.Supervisor("launchd_gui")
    pid, wrapper = 4010, 4008
    launch_status = SimpleNamespace(returncode=0, stdout=f"path = fixture\n\tpid = {wrapper}\n")
    with patch.object(S.subprocess, "run", return_value=launch_status), \
         patch.object(S, "candidates", return_value=(mac,)), \
         patch.object(S, "process_ancestors", return_value={pid, wrapper}):
        assert S.find_supervisor(pid) == mac and mac.owns(pid)
        assert mac.command("stop")[:2] == ["launchctl", "bootout"]
    with patch.object(S.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=f"{wrapper}\n")) as run, \
         patch.object(S, "candidates", return_value=(linux,)), \
         patch.object(S, "process_ancestors", return_value={pid, wrapper}):
        assert S.find_supervisor(pid) == linux
        command = [str(root / "helper"), "update-helper", "op123456"]
        env = {"MINO_SCOUT_HOME": str(root), "HTTPS_PROXY": "fixture-secret"}
        linux.launch_helper(command, cwd=root, env=env, unit_suffix="fixed")
        args = run.call_args.args[0]
        assert args[:2] == ["systemd-run", "--user"] and "--property=Type=exec" in args
        assert "--scope" not in args and "--setenv=HTTPS_PROXY" in args
        assert args[-len(command):] == command and "fixture-secret" not in " ".join(args)
        assert run.call_args.kwargs["env"] == env
    with patch.object(S, "find_supervisor", return_value=mac), \
         patch.object(service, "read_pid", return_value=pid), \
         patch.object(service, "pid_alive", side_effect=[True, False]), \
         patch.object(service, "_signal", side_effect=AssertionError("managed child must not be killed")), \
         patch("mino_scout.tools.keep_alive.process_control.request_local_stop") as mark, \
         patch.object(subprocess, "run") as run:
        result = service.request_stop()
        assert result["ok"] and result["running"] is False
        mark.assert_called_once_with(pid)
        assert run.call_args.args[0] == mac.command("stop")
    actual_cmd = ["/fixture/bin/mino-scout", "run"]
    with patch.object(S, "find_supervisor", return_value=linux), \
         patch.object(S.Supervisor, "launch_helper") as helper, \
         patch("mino_scout.tools.keep_alive.process_control.run_argv", return_value=actual_cmd):
        assert R._schedule_reexec(delay_sec=0.5)["ok"]
        assert helper.call_args.args[0][:3] == [actual_cmd[0], "service-restart", linux.kind]
    with patch.object(S, "saved_supervisor", return_value=linux), \
         patch.object(S, "wait_process") as wait, patch.object(R.time, "sleep"), \
         patch("mino_scout.tools.keep_alive.process_control.stop_requested_for", return_value=True), \
         patch.object(S.Supervisor, "start", side_effect=AssertionError("explicit stop must suppress reexec")):
        assert R.restart_service(linux.kind, pid, 23.0, 0.4) == 0
        wait.assert_called_once_with(pid, 23.0, timeout=120)
    with patch.object(service, "_service_argv", return_value=(Path("/fixture/mino-scout"), ["run"])):
        unit = service._systemd_unit_text()
        assert 'ExecStart="/fixture/mino-scout" "service-run"' in unit and "KillMode=mixed" in unit


def verify_build():
    import time

    opid, pid = "fixture-update", 8400
    requested_at = time.time() - 2
    created = requested_at + 0.5
    live = SimpleNamespace(pid=pid, create_time=lambda: created, is_running=lambda: True, status=lambda: "sleeping")
    manager = Mock(systemd=True, owns=lambda value: value == pid)
    manager.start.return_value = requested_at
    path = F.op_path(opid)
    path.mkdir()
    data = {"operation_id": opid, "state": "restarting", "build_id": "new-build", "parent_pid": 8399,
            "parent_created": requested_at - 30, "source_commit": "a" * 40, "service_owner": "systemd_user"}
    F.write(data)
    sidecar = {"pid": pid, "process_build": {"build_id": "new-build", "dirty": False, "source_commit": "a" * 40},
               "connection": {"registered": True, "connected": True, "last_registered_at": created + 0.1},
               "updated_at": created + 0.1}
    with patch.object(service, "read_pid", return_value=pid), \
         patch.object(S, "saved_supervisor", return_value=manager), \
         patch.object(F.psutil, "Process", return_value=live), \
         patch("mino_scout.tools.keep_alive.runtime_sidecar.read_runtime_sidecar", return_value=sidecar), \
         patch.object(F.subprocess, "Popen", side_effect=AssertionError("cannot detach a managed update")):
        assert F._start_and_verify(data)
    verified = F.read(opid)
    assert verified["state"] == "succeeded" and verified["running_version_verified"]
    assert (verified["child_pid"], verified["child_created"]) == (pid, created)


def remote_verdict_at_deadline():
    # The candidate's real status path confirms its build between the helper's
    # last local observation and its timeout decision.
    pid = os.getpid()
    created = F.psutil.Process(pid).create_time()
    baseline = {"build_id": "baseline", "source_commit": "a" * 40, "dirty": False}
    candidate = {"build_id": "candidate", "source_commit": "b" * 40, "dirty": False}
    for rollback, locally_healthy in ((False, False), (False, True), (True, False)):
        identity = baseline if rollback else candidate
        expected = "rolled_back" if rollback else "succeeded"
        opid = f"deadline-{int(rollback)}-{int(locally_healthy)}"
        directory = F.op_path(opid)
        directory.mkdir()
        data = {"operation_id": opid, "build_id": candidate["build_id"], "source_commit": candidate["source_commit"],
                "previous_build_id": baseline["build_id"], "previous_source_commit": baseline["source_commit"],
                "state": "rollback_verifying" if rollback else "verifying", "parent_pid": 1, "parent_created": 0}
        F.write(data)
        manager = Mock(systemd=True, owns=lambda child: child == pid)
        manager.start.return_value = created - .2
        manager.command.side_effect = lambda op: [op]
        manager.main_pid.return_value = 0
        ran = []
        clock = SimpleNamespace(monotonic=lambda: float(len(ran) * 121), time=F.time.time, sleep=lambda sec: ran.append(True))
        def late_status(*_args, **_kwargs):
            receipt = F.status(opid, identity)
            assert receipt["state"] == expected and receipt["running_version_verified"]
            return locally_healthy
        with patch.object(F, "time", clock), patch.object(service, "read_pid", return_value=pid), \
                patch.object(F, "_confirm_registered_process", return_value=False), \
                patch.object(F, "_candidate_locally_healthy", side_effect=late_status), \
                patch("mino_scout.tools.keep_alive.process_control.stop_requested_for", return_value=False), \
                patch.object(F.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as cmd:
            outcome = F._start_managed_and_verify(data, manager, rollback=rollback)
            assert all(call.args[0] != ["stop"] for call in cmd.call_args_list), "helper stopped a confirmed build"
            assert outcome is True and F.read(opid)["state"] == expected


def stop_wins_and_wait_recovers():
    pid, created = os.getpid(), F.psutil.Process().create_time()
    identity = {"build_id": "baseline", "dirty": False}
    for healthy in (False, True):
        opid = f"rollback-deadline-{int(healthy)}"
        F.op_path(opid).mkdir()
        F.write({"operation_id": opid, "state": "rollback_verifying", "phase": "rolling_back",
                 "build_id": "target", "previous_build_id": "baseline", "child_pid": pid, "child_created": created})
        outcome = F._verification_timeout(opid, rollback=True, healthy=healthy)
        assert outcome == ("awaiting_control_plane" if healthy else False)
        answer = F.status(opid, identity)
        if healthy:
            # Package verifier consumes the actual rollback phase after reconnect.
            assert answer["state"] == "rolled_back" and answer["phase"] == "rolling_back" and not answer.get("reason")
        else:
            assert answer["state"] == "installing" and answer["phase"] == "stopping_unverified"
            assert not answer.get("running_version_verified")


def late_helper(root):
    opid = "launch-fence-fixture"
    binary = root / "bin"
    identity = {"build_id": "old-build", "source_commit": "1" * 40, "dirty": False}
    (binary / "app/mino_scout").mkdir(parents=True)
    (binary / ("mino-scout.exe" if os.name == "nt" else "mino-scout")).touch()
    (binary / "app/mino_scout/BUILD.json").write_text(json.dumps(identity))
    started = threading.Event()
    raced = []
    read_operation = F.read

    def read(operation):
        result = read_operation(operation)
        if operation == opid and result and result["state"] == "installing":
            started.set()
        return result

    with ThreadPoolExecutor(1) as pool:
        def lost_ack(*args, **kwargs):
            raced.append(pool.submit(F.helper, opid))
            assert started.wait(3), "helper did not load the pre-fence receipt"
            raise subprocess.TimeoutExpired("accepted-helper", 10)

        with patch("mino_scout.config.development", return_value=False), patch.object(service, "read_pid", return_value=0), \
             patch.object(F, "read", side_effect=read), patch.object(F, "loaded_build", return_value=identity), \
             patch.object(F, "fixed_url", return_value="https://fixture.invalid/v1/manifest.json"), \
             patch.object(subprocess, "Popen", side_effect=lost_ack), patch.object(F, "_wait_parent") as mutation:
            rejected(subprocess.TimeoutExpired, F.submit, opid, "candidate", release_tag="v1")
            assert raced[0].result(5) == 0
            result = F.status(opid)
            assert (result["state"], result["phase"], result["execution_started"]) == ("failed", "helper_launch_fenced", "no")
            assert not read_operation(opid).get("helper_started")
            mutation.assert_not_called()


def unstarted_handoff():
    from mino_scout.runtime.input_contract import runtime_input_capabilities
    update = next(c for c in runtime_input_capabilities() if c["id"] == "node.update")
    assert P.SCOUT_UPDATE_FENCE_FEATURE in update["features"]
    baseline = {"build_id": "old-build", "dirty": False}
    opid = "before-submit-crash"
    original = {"build_id": "target", "release_tag": "v1", "action": "update", "rollback_of": ""}
    result = F.fence_unstarted(opid, "target", running=baseline, original_params=original)
    assert result["state"] == "failed" and result["phase"] == "unstarted_fenced" and result["execution_started"] == "no"
    with patch("mino_scout.config.development", return_value=False), patch.object(F.subprocess, "Popen") as launch:
        assert F.submit(opid, "target", release_tag="v1") == result
        rejected(ValueError, F.submit, opid, "target", release_tag="different")
        launch.assert_not_called()
    assert F.status(opid) == result
    assert F.fence_unstarted(opid, "target", running=baseline, original_params=original) == result
    broken = F.op_path("missing-receipt")
    broken.mkdir()
    (broken / "helper-bin").mkdir()
    rejected(FileExistsError, F.fence_unstarted, broken.name, "target", running=baseline, original_params=original)
    assert not (broken / "operation.json").exists()


def forced_stop_exit(root):
    from mino_scout.runtime import service_logs

    def child():
        return SimpleNamespace(pid=8402, wait=lambda: -9, stdout=io.BytesIO(), stderr=io.BytesIO())

    with patch.object(service_logs.psutil, "Process", return_value=SimpleNamespace(create_time=lambda: 55.0)), \
         patch.object(service_logs.subprocess, "Popen", side_effect=lambda *_args, **_kw: child()), \
         patch("mino_scout.tools.keep_alive.process_control.stop_requested_for") as stopped:
        stopped.return_value = True
        assert service_logs.supervise(["fixture"], root / "stopped") == 0
        stopped.assert_called_once_with(8402, 55.0)
        stopped.return_value = False
        assert service_logs.supervise(["fixture"], root / "crashed") == 137


if __name__ == "__main__":
    asyncio.run(wire())
    with tempfile.TemporaryDirectory(prefix="scout-supervisor-smoke-") as temp:
        with patch.dict(os.environ, {"MINO_SCOUT_HOME": temp, "MINO_SCOUT_DEV_HOME": temp}):
            handoff(Path(temp))
            verify_build()
            for verify in (remote_verdict_at_deadline, stop_wins_and_wait_recovers):
                with tempfile.TemporaryDirectory(prefix="scout-update-deadline-") as home, \
                        patch.dict(os.environ, {"MINO_SCOUT_HOME": home, "MINO_SCOUT_DEV_HOME": home}):
                    verify()
            late_helper(Path(temp))
            unstarted_handoff()
            forced_stop_exit(Path(temp))
    print("PASS: legacy v2 roundtrip, strict version mismatch, additive feature baseline, managed stop/reexec/update build verification")
