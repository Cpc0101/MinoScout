"""Restart the same installed Scout after its current process exits."""
from __future__ import annotations

import base64
import math
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid

from mino_scout.config import config_dir
from mino_scout.tools.keep_alive.log import SLog

TAG = "ReexecSpawn"
_lock = threading.Lock()
_scheduled = False


def schedule_reexec(*, delay_sec: float = 1.5) -> dict[str, object]:
    global _scheduled
    if str(os.environ.get("MINO_SCOUT_NO_REEXEC") or "").strip():
        return {"ok": True, "skipped": True}
    with _lock:
        if _scheduled:
            return {"ok": True, "already_scheduled": True}
        result = _schedule_reexec(delay_sec=delay_sec)
        _scheduled = True
        return result


def _schedule_reexec(*, delay_sec: float) -> dict[str, object]:
    from mino_scout.tools.keep_alive.process_control import run_argv
    from mino_scout.tools.keep_alive.supervisor import find_supervisor
    argv = run_argv()
    env = {**os.environ, "MINO_SCOUT_HOME": str(config_dir())}
    delay = max(0.4, float(delay_sec))
    service = find_supervisor(os.getpid())
    if service is not None:
        import psutil
        command = [*argv[:-1], "service-restart", service.kind, str(os.getpid()),
                   str(psutil.Process().create_time()), str(delay)]
        service.launch_helper(command, cwd=config_dir(), env=env, unit_suffix=uuid.uuid4().hex)
    elif os.name == "nt":
        literal = lambda value: "'" + str(value).replace("'", "''") + "'"
        script = f"""$ErrorActionPreference = 'Stop'
$old = Get-Process -Id {os.getpid()} -ErrorAction SilentlyContinue
if ($old -and -not $old.WaitForExit(120000)) {{ throw 'Scout did not exit; restart cancelled' }}
Start-Sleep -Milliseconds {int(delay * 1000)}
Set-Location -LiteralPath {literal(config_dir())}
Start-Process -FilePath {literal(argv[0])} -ArgumentList {literal(subprocess.list2cmdline(argv[1:]))} -WindowStyle Hidden -Wait
"""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-EncodedCommand", encoded], env=env,
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW, close_fds=True)
    else:
        script = (
            f"attempt=0; while kill -0 {os.getpid()} 2>/dev/null; do "
            '[ "$attempt" -lt 600 ] || exit 1; sleep 0.2; attempt=$((attempt + 1)); done; '
            f"sleep {delay}; cd {shlex.quote(str(config_dir()))} || exit 1; exec {shlex.join(argv)}"
        )
        subprocess.Popen(["/bin/sh", "-c", script], env=env, start_new_session=True, close_fds=True)
    SLog.i(TAG, "已安排重启以加载新版本")
    return {"ok": True, "mode": "frozen" if getattr(sys, "frozen", False) or len(argv) == 2 else "python"}


def restart_service(kind: str, old_pid: int, old_created: float, delay: float) -> int:
    """Run outside the managed service's cgroup and wait for the exact old child."""
    from mino_scout.tools.keep_alive.supervisor import saved_supervisor, wait_process
    from mino_scout.tools.keep_alive.process_control import stop_requested_for

    service = saved_supervisor(kind)
    if service is None or not math.isfinite(old_created) or not math.isfinite(delay) or not 0 <= delay <= 30:
        return 2
    wait_process(old_pid, old_created, timeout=120)
    time.sleep(delay)
    if stop_requested_for(old_pid, old_created):
        return 0
    service.start()
    return 0
