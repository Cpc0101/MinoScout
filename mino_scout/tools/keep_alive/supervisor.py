"""Identify the service that owns Scout without relying on the child's PID alone."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

_LABEL = "com.mino.scout"
_UNIT = "mino-scout.service"
_INHERITED_UPDATE_ENV = (
    "MINO_SCOUT_HOME", "HOME", "PATH", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "MINO_SLOT_NODE_ID", "MINO_HOST_INSTANCE_ID", "MINO_VM_IMAGE_DIGEST", "MINO_VDEV_MAP",
    "MINO_SLOT_ROLE", "MINO_SLOT_GENERATION", "MINO_ALLOW_PRIVATE_NEXUS", "MINO_ALLOW_INSECURE_HTTP",
    "MINO_NODE_TOKEN_ORIGIN", "MINO_WEB_POOL_TAGS", "MINO_NEXUS_URL", "MINO_NODE_TOKEN",
)


@dataclass(frozen=True)
class Supervisor:
    kind: str

    @property
    def systemd(self) -> bool:
        return self.kind in {"systemd_user", "systemd_system"}

    @property
    def target(self) -> str:
        if self.systemd:
            return _UNIT
        domain = f"gui/{os.getuid()}" if self.kind == "launchd_gui" else "system"
        return f"{domain}/{_LABEL}"

    def command(self, action: str) -> list[str]:
        if self.systemd:
            ctl = ["systemctl", "--user", "--no-ask-password"] if self.kind == "systemd_user" else ["systemctl", "--no-ask-password"]
            if action == "status":
                return [*ctl, "show", "--property=MainPID", "--value", self.target]
            if action in {"start", "stop", "reset-failed"}:
                return [*ctl, action, self.target]
        elif action in {"status", "start", "stop"}:
            return ["launchctl", {"status": "print", "start": "kickstart", "stop": "bootout"}[action], self.target]
        raise ValueError("invalid_scout_service_action")

    def main_pid(self) -> int:
        try:
            result = subprocess.run(self.command("status"), capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return 0
        if result.returncode:
            return 0
        text = result.stdout.strip()
        match = re.fullmatch(r"(\d+)", text) if self.systemd else re.search(r"(?m)^\s*pid = (\d+)\s*$", text)
        return int(match.group(1)) if match else 0

    def unloaded(self) -> bool:
        if self.systemd:
            return False
        try:
            result = subprocess.run(self.command("status"), capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return False
        diagnostic = (result.stderr + result.stdout).casefold()
        return result.returncode != 0 and any(text in diagnostic for text in
                                              ("could not find service", "could not find specified service"))

    def owns(self, pid: int) -> bool:
        return self.main_pid() in process_ancestors(pid)

    def bootstrap(self) -> float:
        """Re-register the exact launchd job after rollback's bootout."""
        plist = (Path.home() / "Library/LaunchAgents" if self.kind == "launchd_gui" else
                 Path("/Library/LaunchDaemons")) / f"{_LABEL}.plist"
        requested_at = time.time()
        subprocess.run(["launchctl", "bootstrap", self.target.rsplit("/", 1)[0], str(plist)],
                       check=True, capture_output=True, timeout=15)
        return requested_at

    def start(self) -> float:
        # launchctl kickstart without -k would otherwise accept a still-running
        # wrapper without creating a new Scout child.
        deadline = time.monotonic() + 12
        while self.main_pid():
            if time.monotonic() >= deadline:
                raise RuntimeError("scout_service_still_running")
            time.sleep(0.2)
        requested_at = time.time()
        subprocess.run(self.command("start"), check=True, capture_output=True, timeout=15)
        return requested_at

    def launch_helper(self, argv: list[str], *, cwd: Path, env: dict[str, str], unit_suffix: str) -> None:
        if self.systemd:
            cmd = ["systemd-run", "--user"] if self.kind == "systemd_user" else ["systemd-run"]
            unit = "mino-scout-maintenance-" + unit_suffix
            # A new service unit owns a separate cgroup; setsid alone would
            # leave the helper in the Scout unit's stop/cleanup cgroup.
            subprocess.run(
                [*cmd, "--no-ask-password", "--collect", "--property=Type=exec", f"--unit={unit}",
                 f"--working-directory={cwd}",
                 *(f"--setenv={name}" for name in _INHERITED_UPDATE_ENV if name in env),
                 "--", *argv],
                env=env, cwd=cwd, check=True, capture_output=True, timeout=10,
            )
        else:
            subprocess.Popen(argv, env=env, cwd=cwd, start_new_session=True, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def process_ancestors(pid: int) -> set[int]:
    if pid <= 1:
        return set()
    try:
        return {pid} | {process.pid for process in psutil.Process(pid).parents() if process.pid > 1}
    except psutil.Error:
        return set()


def candidates() -> tuple[Supervisor, ...]:
    if sys.platform == "darwin":
        return (Supervisor("launchd_gui"), Supervisor("launchd_system"))
    if sys.platform.startswith("linux"):
        kinds = ("systemd_system", "systemd_user") if os.geteuid() == 0 else ("systemd_user", "systemd_system")
        return tuple(Supervisor(kind) for kind in kinds)
    return ()


def find_supervisor(pid: int) -> Supervisor | None:
    ancestors = process_ancestors(pid)
    for target in candidates() if ancestors else ():
        if target.main_pid() in ancestors:
            return target
    return None


def saved_supervisor(kind: str | None) -> Supervisor | None:
    if not kind:
        return None
    for target in candidates():
        if target.kind == kind:
            return target
    raise ValueError("unknown_scout_service_owner")


def wait_process(pid: int, created: float, *, timeout: float) -> None:
    if pid <= 1 or not created > 0:
        raise ValueError("invalid_scout_runtime_identity")
    try:
        process = psutil.Process(pid)
        if process.create_time() == created:
            process.wait(timeout=timeout)
    except psutil.NoSuchProcess:
        pass
