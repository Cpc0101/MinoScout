#!/usr/bin/env python3
"""Exercise crash stop, retained-tree restore and restart under an isolated real service label.

This supervisor gate does not substitute a successful registration or claim a real node.update.
Run on a macOS GUI session or in a disposable Linux systemd container.
"""
from __future__ import annotations

import json
import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout import service
from mino_scout.tools.keep_alive import supervisor as S
from mino_scout.tools.update import fixed_update as F


def check(root):
    label = "com.mino.wave2-" + uuid.uuid4().hex
    mac = sys.platform == "darwin"
    manager = S.Supervisor("launchd_gui" if mac else "systemd_system" if os.geteuid() == 0 else "systemd_user")
    op = "fixture-" + uuid.uuid4().hex
    folder = F.op_path(op)
    folder.mkdir()
    data = {"operation_id": op, "state": "verifying", "parent_pid": 0, "parent_created": 0,
            "build_id": "crash", "previous_build_id": "last-good", "previous_source_commit": "d" * 40}
    F.write(data)
    helper = root / "handoff.py"
    helper.write_text(
        "import os,sys\nfrom pathlib import Path\n"
        + f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})\n"
        + "from mino_scout.tools.keep_alive.supervisor import Supervisor\n"
        + f"m=Supervisor({manager.kind!r}); root=Path({str(root)!r})\n"
        + f"m.launch_helper(['/bin/sh','-c', {('sleep 4; echo survived > '+shlex.quote(str(root / 'helper-survived')))!r}],"
        + f" cwd=root, env=dict(os.environ), unit_suffix={uuid.uuid4().hex!r})\n"
    )
    for path, build in [(root / "bin", "crash"), (folder / "previous-bin", "last-good")]:
        meta = path / "app/mino_scout/BUILD.json"
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({"build_id": build, "dirty": False, "source_commit": "d" * 40}))
        exe = path / "mino-scout"
        if build == "crash":
            body = (f'test -f {shlex.quote(str(root / "armed"))} || exit 0\n'
                    f'echo $$ > {shlex.quote(str(root / "scout.pid"))}\n'
                    f'if mkdir {shlex.quote(str(root / "launched"))} 2>/dev/null; then '
                    f'{shlex.quote(sys.executable)} {shlex.quote(str(helper))} || exit 28; fi\n'
                    'sleep 2\nexit 27\n')
        else:
            body = f'echo $$ > {shlex.quote(str(root / "restored.pid"))}\nexec /bin/sleep 60\n'
        exe.write_text("#!/bin/sh\n" + body)
        exe.chmod(0o755)
    with patch.object(S, "_LABEL", label), patch.object(S, "_UNIT", label + ".service"):
        ctl = manager.command("start")[:-2] if not mac else []
        runtime_link = None
        try:
            if mac:
                plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
                plist.parent.mkdir(parents=True)
                payload = service._launch_agent_payload()
                assert payload["AbandonProcessGroup"] is True and payload["KeepAlive"] == {"SuccessfulExit": False}
                payload.update(Label=label, ProgramArguments=[str(root / "bin/mino-scout")])
                # Disable output files: no managed user paths or package dirs are used.
                for key in ("StandardOutPath", "StandardErrorPath"):
                    payload.pop(key)
                plist.write_bytes(plistlib.dumps(payload))
                subprocess.run(["launchctl", "bootstrap", manager.target.rsplit("/", 1)[0], str(plist)], check=True)
            else:
                unit = root / manager.target
                unit.write_text("[Service]\nType=simple\nRestart=on-failure\nRestartSec=1\n"
                                f'ExecStart="{root}/bin/mino-scout"\n')
                subprocess.run([*ctl, "link", "--runtime", str(unit)], check=True)
                runtime_link = True
                subprocess.run([*ctl, "daemon-reload"], check=True)
            (root / "armed").touch()
            assert not F._start_managed_and_verify(data, manager, rollback=False)
            verdict = F.read(op)
            exited = verdict["candidate_exit"]
            assert not manager.main_pid() and verdict.get("startup_error") and exited["service_owner"] == manager.kind
            assert exited["pid"] > 1 and exited["created_at"] <= exited["observed_at"]
            F._restore_previous(data)
            if mac:
                assert F.read(op)["service_booted_out"]
                manager.bootstrap()
            else:
                subprocess.run(manager.command("reset-failed"), capture_output=True)
                manager.start()
            end = time.monotonic() + 10
            marker = root / "restored.pid"
            while time.monotonic() < end:
                if (marker.exists() and int(marker.read_text()) != exited["pid"] and manager.owns(int(marker.read_text()))
                        and (root / "helper-survived").is_file()):
                    break
                time.sleep(.1)
            else:
                raise AssertionError("helper did not survive or restored binary did not run in the original service")
        finally:
            subprocess.run(manager.command("stop"), capture_output=True, timeout=20)
            if runtime_link:
                subprocess.run([*ctl, "disable", "--runtime", manager.target], check=True)
                subprocess.run([*ctl, "daemon-reload"], check=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-supervisor-gate-") as temp:
        root = Path(temp) / "node"
        with patch.dict(os.environ, {"HOME": temp, "MINO_SCOUT_DEV_HOME": str(root), "MINO_SCOUT_HOME": str(root)}):
            check(root)
    print("PASS: isolated managed crash stopped, retained build restored and restarted by original supervisor")
