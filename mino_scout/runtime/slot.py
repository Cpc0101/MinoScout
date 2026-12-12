"""Managed logical slot identity, virtual device mapping, and drain coordination.

Allows an external host orchestrator (e.g. cc-mobile EdgePool) to run MinoScout
inside ephemeral cloud/edge VMs without causing device ID explosion:
  - MINO_SLOT_NODE_ID       : stable 16-char [a-z0-9] logical node_id across VM rotations
  - MINO_HOST_INSTANCE_ID   : ephemeral host/VM instance id (audit metadata only)
  - MINO_VM_IMAGE_DIGEST    : optional container/VM image digest (audit metadata only)
  - MINO_VDEV_MAP           : JSON array mapping physical adb targets to fixed logical SNs
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from contextlib import contextmanager
import time
from typing import Any
import uuid

_SLOT_ID_RE = re.compile(r"^[a-z0-9]{16}$")
_FORBIDDEN_SN_PREFIXES = ("desktop:", "mac:", "win:")
_MAX_AUDIT_LEN = 128
_MAX_TAG_LEN = 64
_MAX_TAGS = 32


@dataclass(frozen=True)
class VDevMapping:
    transport: str
    target: str
    logical_sn: str
    pool_tags: tuple[str, ...] = ()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slot_node_id() -> str:
    """Return validated MINO_SLOT_NODE_ID or empty string when unmanaged."""
    raw = str(os.environ.get("MINO_SLOT_NODE_ID") or "").strip().lower()
    if not raw:
        return ""
    if not _SLOT_ID_RE.fullmatch(raw):
        raise ValueError("invalid_slot_node_id: MINO_SLOT_NODE_ID must match ^[a-z0-9]{16}$")
    return raw


def slot_managed() -> bool:
    return bool(slot_node_id())


def host_instance_id() -> str:
    value = str(os.environ.get("MINO_HOST_INSTANCE_ID") or "").strip()
    if slot_managed() and (not value or len(value) > _MAX_AUDIT_LEN):
        raise ValueError("invalid_host_instance_id")
    return value[:_MAX_AUDIT_LEN]


def vm_image_digest() -> str:
    return str(os.environ.get("MINO_VM_IMAGE_DIGEST") or "").strip()[:_MAX_AUDIT_LEN]


def activation_file() -> Path:
    from mino_scout.config import config_dir
    return config_dir() / "slot_activation.json"


def _activation_state() -> dict[str, Any]:
    if not slot_managed():
        return {}
    data = _read_json(activation_file())
    if data.get("host_instance_id") != host_instance_id() or data.get("slot_node_id") != slot_node_id():
        return {}
    return data


def slot_role() -> str:
    """Return the effective active, standby or retired role (empty when unmanaged)."""
    if not slot_managed():
        return ""
    activation = _activation_state()
    if activation.get("retired"):
        return "retired"
    if activation.get("activated"):
        return "active"
    raw = str(os.environ.get("MINO_SLOT_ROLE") or "").strip().lower()
    if raw not in {"active", "standby"}:
        raise ValueError("invalid_slot_role")
    return raw


def is_standby() -> bool:
    """True when managed slot is pre-warmed as standby and has not yet been activated."""
    return slot_managed() and slot_role() in {"standby", "retired"}


def slot_generation() -> int:
    """Return monotonic host-assigned slot generation (0 when unset)."""
    if not slot_managed():
        return 0
    act = _activation_state()
    act_gen = int(act.get("slot_generation") or 0) if act else 0
    raw = str(os.environ.get("MINO_SLOT_GENERATION") or "").strip()
    env_gen = 0
    if raw:
        try:
            env_gen = int(raw)
        except ValueError:
            raise ValueError("invalid_slot_generation: MINO_SLOT_GENERATION must be a non-negative integer") from None
        if env_gen < 0:
            raise ValueError("invalid_slot_generation: MINO_SLOT_GENERATION must be >= 0")
    result = act_gen if act else env_gen
    if slot_managed() and slot_role() == "active" and result < 1:
        raise ValueError("slot_generation_required")
    return result


def _normalize_tags(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("invalid_vdev_map: pool_tags must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = str(item or "").strip()
        if not tag or len(tag) > _MAX_TAG_LEN or any(c.isspace() for c in tag):
            raise ValueError(f"invalid_vdev_map: invalid pool tag {item!r}")
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
        if len(out) > _MAX_TAGS:
            raise ValueError("invalid_vdev_map: too many pool_tags")
    return tuple(out)


def vdev_mappings() -> list[VDevMapping]:
    """Parse and validate MINO_VDEV_MAP JSON array."""
    raw = str(os.environ.get("MINO_VDEV_MAP") or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid_vdev_map: {exc}") from None
    if not isinstance(parsed, list):
        raise ValueError("invalid_vdev_map: expected JSON array")
    out: list[VDevMapping] = []
    seen_targets: set[tuple[str, str]] = set()
    seen_sns: set[str] = set()
    for idx, entry in enumerate(parsed):
        if not isinstance(entry, dict):
            raise ValueError(f"invalid_vdev_map[{idx}]: entry must be object")
        transport = str(entry.get("transport") or "adb").strip().lower()
        if transport not in {"adb"}:
            raise ValueError(f"invalid_vdev_map[{idx}]: unsupported transport {transport!r}")
        target = str(entry.get("target") or "").strip()
        logical_sn = str(entry.get("logical_sn") or "").strip()
        if not target or any(c.isspace() for c in target):
            raise ValueError(f"invalid_vdev_map[{idx}]: target required")
        if (not logical_sn or len(logical_sn) > 128 or any(c.isspace() for c in logical_sn)
                or logical_sn.startswith(_FORBIDDEN_SN_PREFIXES)):
            raise ValueError(f"invalid_vdev_map[{idx}]: logical_sn invalid")
        key = (transport, target)
        if key in seen_targets or logical_sn in seen_sns:
            raise ValueError(f"invalid_vdev_map[{idx}]: duplicate target or logical_sn")
        seen_targets.add(key)
        seen_sns.add(logical_sn)
        out.append(VDevMapping(
            transport=transport,
            target=target,
            logical_sn=logical_sn,
            pool_tags=_normalize_tags(entry.get("pool_tags")),
        ))
    return out


def resolve_adb_serial(sn: str) -> str:
    """Translate a logical virtual device SN back to its physical ADB target."""
    key = str(sn or "").strip()
    if not key:
        return ""
    for mapping in vdev_mappings():
        if mapping.transport == "adb" and mapping.logical_sn == key:
            return mapping.target
    return key


def web_pool_tags() -> list[str]:
    raw = str(os.environ.get("MINO_WEB_POOL_TAGS") or "").strip()
    base = ["web", "virtual"]
    if not raw:
        return base
    extras = [p.strip() for p in raw.split(",") if p.strip()]
    out = list(base)
    for tag in extras:
        if tag not in out and len(tag) <= _MAX_TAG_LEN and not any(c.isspace() for c in tag):
            out.append(tag)
    return out[:_MAX_TAGS]


def apply_vdev_mappings(devices: list[Any], *, scout_id: str) -> list[Any]:
    """Rewrite discovered devices according to slot management rules.

    When neither MINO_SLOT_NODE_ID nor MINO_VDEV_MAP is set, returns devices untouched.
    When managed:
      - Only mapped Android ADB targets are reported, rewritten to fixed logical_sn
        with device_kind='virtual_slot' and pool_tags. Unmapped dynamic devices are dropped.
      - Mapped Android targets not currently visible in `adb devices` are reported as
        disconnected so the fixed slot roster stays deterministic.
      - Web slot `web{scout_id}` is tagged with device_kind='virtual_slot' and web pool_tags.
    """
    managed = slot_managed()
    mappings = vdev_mappings()
    if not managed and not mappings:
        return devices

    from mino_scout.server_comm import protocol as P

    adb_by_target = {m.target: m for m in mappings if m.transport == "adb"}
    out: list[P.DeviceManifest] = []
    matched_targets: set[str] = set()

    for dev in devices:
        plat = str(getattr(dev, "platform", "") or "").lower()
        if plat == "android":
            mapping = adb_by_target.get(str(dev.sn or "").strip())
            if mapping is None:
                # Strict managed mode: drop unmapped dynamic devices to prevent ID explosion.
                continue
            matched_targets.add(mapping.target)
            out.append(replace(
                dev,
                sn=mapping.logical_sn,
                device_kind="virtual_slot",
                pool_tags=list(mapping.pool_tags),
            ))
        elif plat == "web" and managed and str(dev.sn or "") == f"web{scout_id}":
            out.append(replace(
                dev,
                device_kind="virtual_slot",
                pool_tags=web_pool_tags(),
            ))
        else:
            out.append(dev)

    for mapping in mappings:
        if mapping.transport == "adb" and mapping.target not in matched_targets:
            out.append(P.DeviceManifest(
                sn=mapping.logical_sn,
                platform="android",
                channels={"adb": "disconnected"},
                device_kind="virtual_slot",
                pool_tags=list(mapping.pool_tags),
            ))

    return out


# ---------------- Drain & live slot status files (zero-port IPC) ----------------


def drain_file() -> Path:
    from mino_scout.config import config_dir
    return config_dir() / "slot_drain.json"


def slot_status_file() -> Path:
    from mino_scout.config import config_dir
    return config_dir() / "slot_status.json"


def _atomic_write_json(path: Path, data: dict[str, Any], *, durable: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        tmp.replace(path)
        if durable and os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("slot_marker_invalid")
        return raw
    except FileNotFoundError:
        return {}


@contextmanager
def _control_lock():
    from mino_scout.runtime.script_workspace import _lock_fd, _unlock_close
    directory = activation_file().parent
    directory.mkdir(parents=True, exist_ok=True)
    fd = _lock_fd(directory / "slot_control.lock", create=True, blocking=True)
    if fd is None:
        raise ValueError("slot_control_unavailable")
    try:
        yield
    finally:
        _unlock_close(fd)


def _scope() -> dict:
    sid, inst = slot_node_id(), host_instance_id()
    if not sid or not inst:
        raise ValueError("managed_slot_required")
    return {"slot_node_id": sid, "host_instance_id": inst}


def _control_marker():
    data = _read_json(drain_file())
    if slot_managed() and (data.get("host_instance_id") != host_instance_id() or data.get("slot_node_id") != slot_node_id()):
        return {}
    return data


def current_drain_request() -> dict[str, Any]:
    marker = _control_marker()
    return marker if marker.get("draining") else {}


def is_draining() -> bool:
    return bool(current_drain_request())


def request_drain(*, reason: str = "host_handoff", drain_request_id: str = "") -> dict[str, Any]:
    from mino_scout.config import resolve_scout_id
    if slot_managed() and slot_role() != "active":
        raise ValueError("slot_not_active")
    if drain_request_id and not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", drain_request_id):
        raise ValueError("invalid_drain_request_id")
    with _control_lock():
        marker = _control_marker()
        if marker.get("draining"):
            if drain_request_id and marker.get("drain_request_id") != drain_request_id:
                raise ValueError("drain_in_progress")
            return marker
        if drain_request_id and marker.get("drain_request_id") == drain_request_id:
            raise ValueError("drain_already_resumed")
        payload = {
            "draining": True, "drain_request_id": drain_request_id or uuid.uuid4().hex,
            "reason": str(reason)[:128], "requested_at": _now_iso(), "requested_ts": time.time(),
            "slot_node_id": slot_node_id() or resolve_scout_id(persist=False),
            "host_instance_id": host_instance_id(),
        }
        _atomic_write_json(drain_file(), payload)
        return payload


def clear_drain_on_startup() -> None:
    with _control_lock():
        if not slot_managed() or not _control_marker():
            drain_file().unlink(missing_ok=True)


def _process_started(pid: int):
    import psutil
    try:
        return psutil.Process(pid).create_time() if pid > 0 else None
    except psutil.Error:
        return None


def _same_process(live, pid: int):
    return bool(pid > 0 and live.get("pid") == pid and live.get("pid_created_at")
                and live["pid_created_at"] == _process_started(pid))


def _live_receipt():
    from mino_scout.service import read_pid
    live = _read_json(slot_status_file())
    pid = read_pid()
    if not _same_process(live, pid):
        return {}
    return live


def _wait_online(scope, generation, request_id, since, timeout):
    deadline = time.monotonic() + max(0, timeout)
    while True:
        live = _live_receipt()
        if (all(live.get(k) == v for k, v in scope.items()) and live.get("slot_generation") == generation
                and live.get("state") == "online" and live.get("registered") is True
                and live.get("node_connection_generation") and live.get("process_generation")
                and live.get("confirmed_request_id") == request_id
                and live.get("state_confirmed") is True and since <= live.get("updated_ts", 0) <= time.time() + 1):
            with _control_lock():
                marker = _control_marker()
                if (not marker.get("draining") and marker.get("drain_request_id", "") == request_id
                        and not is_standby() and _live_receipt() == live):
                    return {"ok": True, "registered": True, "node_connection_generation": live["node_connection_generation"],
                            "process_generation": live["process_generation"], "pid": live["pid"]}
        if time.monotonic() >= deadline:
            return {"ok": False, "registered": False, "error": "slot_state_unconfirmed"}
        time.sleep(min(0.1, max(0, deadline-time.monotonic())))


def activate_slot(*, generation: int = 0, timeout_sec: float = 45.0) -> dict[str, Any]:
    scope = _scope()
    if generation < 1:
        raise ValueError("slot_generation_required")
    with _control_lock():
        prev = _activation_state()
        if generation < int(prev.get("slot_generation") or 0) or (
                generation == prev.get("slot_generation") and prev.get("retired")):
            raise ValueError("slot_generation_stale")
        marker = _control_marker()
        if marker.get("draining"):
            raise ValueError("slot_draining")
        env_gen = os.environ.get("MINO_SLOT_GENERATION")
        if env_gen and int(env_gen) not in (0, generation):
            raise ValueError("slot_generation_conflict")
        if prev.get("activated") and generation != prev.get("slot_generation"):
            raise ValueError("slot_generation_conflict")
        if not prev.get("activated"):
            _atomic_write_json(activation_file(), {**scope, "activated": True, "slot_generation": generation})
        since = time.time()
    receipt = _wait_online(scope, generation, marker.get("drain_request_id", ""), since, timeout_sec)
    return {**receipt, **scope, "slot_generation": generation, "activated": receipt["ok"]}


def resume_slot(*, drain_request_id: str = "", timeout_sec: float = 45.0) -> dict[str, Any]:
    from mino_scout.config import resolve_scout_id
    scope = _scope() if slot_managed() else {"slot_node_id": resolve_scout_id(persist=False), "host_instance_id": host_instance_id()}
    with _control_lock():
        marker = _control_marker()
        if not drain_request_id or marker.get("drain_request_id") != drain_request_id:
            return {"ok": False, "error": "drain_request_id_mismatch"}
        if _activation_state().get("retired"):
            return {"ok": False, "error": "slot_retired"}
        if marker.get("draining"):
            _atomic_write_json(drain_file(), {**marker, "draining": False, "resumed_ts": time.time()})
        since = time.time()
    receipt = _wait_online(scope, slot_generation(), drain_request_id, since, timeout_sec)
    return {**receipt, **scope, "drain_request_id": drain_request_id, "resumed": receipt["ok"]}


def stop_slot(*, timeout_sec: float = 15.0, drain_request_id: str = "") -> dict[str, Any]:
    from mino_scout.service import daemon_lock_idle, pid_alive, read_pid
    from mino_scout.tools.keep_alive.process_control import request_local_stop
    scope = _scope()
    with _control_lock():
        marker = _control_marker()
        if (not drain_request_id or marker.get("drain_request_id") != drain_request_id
                or not marker.get("draining") or not marker.get("drained")
                or marker.get("slot_generation") != slot_generation()):
            return {"ok": False, "error": "drain_receipt_required"}
        _atomic_write_json(activation_file(), {**scope, "retired": True, "slot_generation": marker["slot_generation"]})
        pid = read_pid()
        live = _read_json(slot_status_file())
        if _same_process(live, pid):
            request_local_stop(pid, expected_created_at=live["pid_created_at"])
    deadline = time.monotonic() + max(0, timeout_sec)
    while not daemon_lock_idle() or (pid_alive(pid) and read_pid() == pid and _same_process(live, pid)):
        if time.monotonic() >= deadline:
            return {"ok": False, "error": "stop_timeout"}
        time.sleep(.1)
    return {"ok": True, "stopped": True, **scope, "drain_request_id": drain_request_id}


def write_live_slot_status(
    *,
    node_id: str,
    state: str,
    active_runs: list[str],
    devices: list[Any],
    registered: bool = False,
    drain_announced: bool = False,
    drain_request_id: str = "",
    process_generation: str = "",
    pending_admissions: int = 0,
    pending_record_sync: int = 0,
    confirmed_request_id: str = "",
    node_connection_generation: str = "",
    state_confirmed: bool = False,
) -> None:
    vdevs = [
        {
            "sn": str(getattr(d, "sn", "") or ""),
            "platform": str(getattr(d, "platform", "") or ""),
            "device_kind": str(getattr(d, "device_kind", "") or ""),
            "pool_tags": list(getattr(d, "pool_tags", None) or []),
            "channels": dict(getattr(d, "channels", None) or {}),
        }
        for d in (devices or [])
    ]
    now_iso = _now_iso()
    now_ts = time.time()
    payload = {
        "slot_node_id": node_id,
        "slot_managed": slot_managed(),
        "slot_role": slot_role(),
        "slot_generation": slot_generation(),
        "host_instance_id": host_instance_id(),
        "image_digest": vm_image_digest(),
        "process_generation": str(process_generation or ""),
        "state": state,
        "registered": bool(registered),
        "drain_announced": bool(drain_announced),
        "confirmed_request_id": confirmed_request_id,
        "state_confirmed": state_confirmed,
        "node_connection_generation": node_connection_generation,
        "drain_request_id": str(drain_request_id or ""),
        "acknowledged_at": now_iso if drain_request_id else "",
        "active_tasks": len(active_runs),
        "active_runs": list(active_runs),
        "pending_admissions": int(pending_admissions),
        "pending_record_sync": int(pending_record_sync),
        "vdevs": vdevs,
        "pid": os.getpid(),
        "pid_created_at": _process_started(os.getpid()),
        "updated_at": now_iso,
        "updated_ts": now_ts,
    }
    path = slot_status_file()
    try:
        with _control_lock():
            try:
                _atomic_write_json(path, payload, durable=False)
            except OSError:
                # A failed replacement may leave the previous zero-count receipt on disk.
                path.unlink(missing_ok=True)
                raise
    except (OSError, ValueError) as exc:
        from mino_scout.tools.keep_alive.log import SLog
        SLog.w("Slot", f"状态回执未能发布: {type(exc).__name__}")


def read_slot_status(*, records_root: Path | None = None, account_profile: str = "") -> dict[str, Any]:
    from mino_scout.config import resolve_scout_id
    from mino_scout.service import daemon_lock_idle, pid_alive, read_pid
    from mino_scout.runtime.slot_records import records_statistics, resolve_records_root

    live = _read_json(slot_status_file())
    cur_inst = host_instance_id()
    live_inst = str(live.get("host_instance_id") or "").strip()
    managed = slot_managed()
    if live_inst != cur_inst or bool(live.get("slot_managed")) != managed or (managed and live.get("slot_node_id") != slot_node_id()):
        live = {}
    pid = int(read_pid() or 0)
    known_pid = pid_alive(pid) and _same_process(live, pid)
    running = known_pid or not daemon_lock_idle()
    if not known_pid:
        live = {}
    marker = _control_marker()
    draining = bool(marker.get("draining"))

    if running:
        if slot_role() == "retired":
            state = "retired"
        elif is_standby():
            state = "standby"
        elif draining or live.get("state") == "draining":
            state = "draining"
        else:
            state = str(live.get("state") or "unknown")
        active_tasks = int(live.get("active_tasks") or 0)
        active_runs = list(live.get("active_runs") or [])
        pending_admissions = int(live.get("pending_admissions") or 0)
        pending_record_sync = int(live.get("pending_record_sync") or 0)
        vdevs = list(live.get("vdevs") or [])
    else:
        state = "retired" if slot_role() == "retired" else "standby" if is_standby() else "stopped"
        active_tasks = 0
        active_runs = []
        pending_admissions = 0
        pending_record_sync = 0
        vdevs = [
            {
                "sn": m.logical_sn,
                "platform": "android" if m.transport == "adb" else m.transport,
                "device_kind": "virtual_slot",
                "pool_tags": list(m.pool_tags),
                "channels": {},
            }
            for m in vdev_mappings()
        ]

    resolved_root, resolved_profile = (
        (records_root, account_profile)
        if records_root is not None
        else resolve_records_root(account_profile=account_profile, allow_missing=True)
    )
    manifest = records_statistics(resolved_root, account_profile=resolved_profile)
    # Ordinary Scouts have no slot state to acknowledge; their REGISTERED plus a fresh heartbeat suffices.
    state_ok = not (managed or marker) or (
        live.get("state_confirmed") is True and live.get("state") == ("draining" if draining else "online")
        and live.get("confirmed_request_id") == marker.get("drain_request_id", "")
    )
    return {
        "ok": manifest.get("ok") is True,
        **({"scan_errors": manifest["scan_errors"]} if manifest.get("scan_errors") else {}),
        "registered": bool(running and not is_standby() and live.get("registered") and state_ok
                           and live.get("process_generation") and live.get("node_connection_generation")
                           and live.get("slot_generation") == slot_generation()
                           and 0 <= time.time() - live.get("updated_ts", 0) < 30),
        "node_connection_generation": live.get("node_connection_generation", ""),
        "process_generation": live.get("process_generation", ""),
        "drain_request_id": marker.get("drain_request_id", ""),
        "slot_node_id": slot_node_id() or str(live.get("slot_node_id") or "") or resolve_scout_id(persist=False),
        "slot_managed": slot_managed() or bool(live.get("slot_managed")),
        "slot_role": slot_role(),
        "slot_generation": slot_generation() or int(live.get("slot_generation") or 0),
        "host_instance_id": cur_inst or str(live.get("host_instance_id") or ""),
        "image_digest": vm_image_digest() or str(live.get("image_digest") or ""),
        "running": running,
        "pid": pid if known_pid else 0,
        "state": state,
        "draining": draining,
        "active_tasks": active_tasks,
        "active_runs": active_runs,
        "pending_admissions": pending_admissions,
        "pending_record_sync": pending_record_sync,
        "vdevs": vdevs,
        "records_root": str(resolved_root) if resolved_root else "",
        "records_bytes": int(manifest.get("total_bytes") or 0),
        "records_count": int(manifest.get("records_count") or 0),
        "updated_at": str(live.get("updated_at") or ""),
    }


def wait_for_drain(*, timeout_sec: float = 900.0, poll_sec: float = 0.5, max_status_age_sec: float = 30.0, drain_request_id: str = "", reason: str = "cli_drain") -> dict[str, Any]:
    """Request drain and wait for a fresh, instance-matched receipt with 0 active/admitting/pending-sync work."""
    from mino_scout.service import read_pid

    req = request_drain(reason=reason, drain_request_id=drain_request_id)
    req_id = str(req["drain_request_id"])
    req_ts = float(req["requested_ts"])
    req_inst = str(req.get("host_instance_id") or "").strip()
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    last_reason = "awaiting_live_receipt"
    while True:
        live = _read_json(slot_status_file())
        running = _same_process(live, read_pid())
        # Running daemon MUST produce a fresh, instance-matched receipt acknowledging this exact drain request.
        live_inst = str(live.get("host_instance_id") or "").strip()
        live_req_id = str(live.get("drain_request_id") or "").strip()
        live_updated = float(live.get("updated_ts") or 0.0)
        now_ts = time.time()
        active_tasks = int(live.get("active_tasks") or 0)
        pending_admissions = int(live.get("pending_admissions") or 0)
        pending_record_sync = int(live.get("pending_record_sync") or 0)
        state = str(live.get("state") or "")
        registered = live.get("registered") is True
        drain_announced = live.get("drain_announced") is True

        if not live:
            last_reason = "slot_status_missing"
        elif req_inst and live_inst != req_inst:
            last_reason = "slot_status_instance_mismatch"
        elif live_req_id != req_id or live.get("confirmed_request_id") != req_id:
            last_reason = "drain_not_acknowledged"
        elif live_updated < req_ts or not -1 <= now_ts - live_updated <= max_status_age_sec:
            last_reason = "slot_status_stale"
        elif not running or not live.get("process_generation") or not live.get("node_connection_generation"):
            last_reason = "slot_process_unconfirmed"
        elif live.get("slot_node_id") != req["slot_node_id"] or live.get("slot_generation") != slot_generation():
            last_reason = "slot_scope_mismatch"
        elif (any(type(live.get(k)) is not int for k in ("active_tasks", "pending_admissions", "pending_record_sync"))
              or pending_admissions < 0 or pending_record_sync < 0):
            last_reason = "drain_audit_unavailable"
        elif live.get("active_tasks") != 0:
            last_reason = "active_tasks_remaining"
        elif live.get("pending_admissions") != 0:
            last_reason = "pending_admissions_remaining"
        elif live.get("pending_record_sync") != 0:
            last_reason = "pending_record_sync_remaining"
        elif state != "draining" or not registered or not drain_announced or live.get("state_confirmed") is not True:
            last_reason = "drain_not_announced"
        else:
            with _control_lock():
                marker = current_drain_request()
                if marker.get("drain_request_id") != req_id:
                    return {"ok": False, "error": "drain_superseded"}
                if (_live_receipt() == live and -1 <= time.time() - live_updated <= max_status_age_sec):
                    _atomic_write_json(drain_file(), {**marker, "drained": True, "slot_generation": live["slot_generation"]})
                    return {
                        "ok": True, "drained": True, "drain_request_id": req_id, "drain_announced": drain_announced,
                        "registered": registered, "remaining_active": 0, "pending_admissions": 0, "pending_record_sync": 0,
                        "process_generation": str(live.get("process_generation") or ""),
                        "acknowledged_at": str(live.get("acknowledged_at") or live.get("updated_at") or ""),
                        "state": "draining", "slot_node_id": req["slot_node_id"],
                        "slot_generation": live["slot_generation"], "host_instance_id": req_inst, "drained_at": _now_iso(),
                    }
                last_reason = "drain_receipt_changed"

        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "drained": False,
                "error": "drain_timeout",
                "reason": last_reason,
                "drain_request_id": req_id,
                "remaining_active": active_tasks if live else -1,
                "pending_admissions": pending_admissions if live else -1,
                "pending_record_sync": pending_record_sync if live else -1,
                "state": state or "unknown",
                "slot_node_id": req["slot_node_id"],
                "host_instance_id": req_inst,
            }
        time.sleep(max(0.05, min(poll_sec, deadline - time.monotonic())))
