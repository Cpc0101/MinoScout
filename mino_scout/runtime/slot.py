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
import signal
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
    return str(os.environ.get("MINO_HOST_INSTANCE_ID") or "").strip()[:_MAX_AUDIT_LEN]


def vm_image_digest() -> str:
    return str(os.environ.get("MINO_VM_IMAGE_DIGEST") or "").strip()[:_MAX_AUDIT_LEN]


def activation_file() -> Path:
    from mino_scout.config import config_dir
    return config_dir() / "slot_activation.json"


def _activation_state() -> dict[str, Any]:
    data = _read_json(activation_file())
    if not data or not data.get("activated"):
        return {}
    cur_inst = host_instance_id()
    rec_inst = str(data.get("host_instance_id") or "").strip()
    if cur_inst and rec_inst and rec_inst != cur_inst:
        return {}
    cur_slot = slot_node_id()
    rec_slot = str(data.get("slot_node_id") or "").strip().lower()
    if cur_slot and rec_slot and rec_slot != cur_slot:
        return {}
    return data


def slot_role() -> str:
    """Return effective slot role ('active' | 'standby' | '')."""
    if _activation_state():
        return "active"
    raw = str(os.environ.get("MINO_SLOT_ROLE") or "").strip().lower()
    if raw in {"active", "standby"}:
        return raw
    return ""


def is_standby() -> bool:
    """True when managed slot is pre-warmed as standby and has not yet been activated."""
    return slot_managed() and slot_role() == "standby"


def slot_generation() -> int:
    """Return monotonic host-assigned slot generation (0 when unset)."""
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
    return max(act_gen, env_gen)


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


def _atomic_write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def current_drain_request() -> dict[str, Any]:
    """Return the active drain request payload if it applies to the current host instance."""
    data = _read_json(drain_file())
    if not data.get("draining"):
        return {}
    cur_inst = host_instance_id()
    req_inst = str(data.get("host_instance_id") or "").strip()
    if cur_inst and req_inst and req_inst != cur_inst:
        return {}
    return data


def is_draining() -> bool:
    return bool(current_drain_request())


def request_drain(*, reason: str = "host_handoff") -> dict[str, Any]:
    from mino_scout.config import resolve_scout_id
    now_ts = time.time()
    payload = {
        "draining": True,
        "drain_request_id": uuid.uuid4().hex,
        "reason": str(reason or "host_handoff")[:128],
        "requested_at": _now_iso(),
        "requested_ts": now_ts,
        "slot_node_id": slot_node_id() or resolve_scout_id(persist=False),
        "host_instance_id": host_instance_id(),
    }
    _atomic_write_json(drain_file(), payload)
    return payload


def clear_drain() -> None:
    try:
        drain_file().unlink()
    except OSError:
        pass


def clear_drain_on_startup() -> None:
    """Clear stale drain markers from previous instances while preserving an active drain on same-instance restart."""
    data = _read_json(drain_file())
    if not data:
        return
    cur_inst = host_instance_id()
    req_inst = str(data.get("host_instance_id") or "").strip()
    if cur_inst and req_inst and req_inst == cur_inst and data.get("draining"):
        # Same host instance crashed/restarted while draining: keep drain intent intact.
        return
    clear_drain()


def activate_slot(*, generation: int = 0) -> dict[str, Any]:
    """Promote a standby slot instance to active and record its authorized slot_generation."""
    from mino_scout.config import resolve_scout_id
    from mino_scout.service import pid_alive, read_pid

    if generation < 0:
        raise ValueError("invalid_slot_generation: generation must be >= 0")
    effective_gen = max(int(generation), slot_generation())
    sid = slot_node_id() or resolve_scout_id(persist=False)
    inst = host_instance_id()
    payload = {
        "activated": True,
        "slot_node_id": sid,
        "host_instance_id": inst,
        "slot_generation": effective_gen,
        "activated_at": _now_iso(),
        "activated_ts": time.time(),
    }
    _atomic_write_json(activation_file(), payload)
    # Clear any stale drain file belonging to a prior instance; fresh activation starts online.
    clear_drain()
    live = _read_json(slot_status_file())
    pid = int(live.get("pid") or read_pid() or 0)
    running = pid_alive(pid) if pid > 0 else False
    return {
        "ok": True,
        "activated": True,
        "slot_node_id": sid,
        "host_instance_id": inst,
        "slot_generation": effective_gen,
        "daemon_running": running,
        "pid": pid if running else 0,
        "activated_at": payload["activated_at"],
    }


def resume_slot(*, drain_request_id: str = "") -> dict[str, Any]:
    """Explicitly cancel draining on the current host instance (used on pre-activation handoff rollback)."""
    from mino_scout.config import resolve_scout_id
    from mino_scout.service import pid_alive, read_pid

    req = _read_json(drain_file())
    if drain_request_id and req and str(req.get("drain_request_id") or "") not in {"", drain_request_id}:
        return {
            "ok": False,
            "resumed": False,
            "error": "drain_request_id_mismatch",
            "expected_drain_request_id": drain_request_id,
            "actual_drain_request_id": str(req.get("drain_request_id") or ""),
        }
    cur_inst = host_instance_id()
    req_inst = str(req.get("host_instance_id") or "").strip() if req else ""
    if cur_inst and req_inst and req_inst != cur_inst:
        return {
            "ok": False,
            "resumed": False,
            "error": "host_instance_mismatch",
            "expected_host_instance_id": cur_inst,
            "actual_host_instance_id": req_inst,
        }
    clear_drain()
    live = _read_json(slot_status_file())
    pid = int(live.get("pid") or read_pid() or 0)
    running = pid_alive(pid) if pid > 0 else False
    return {
        "ok": True,
        "resumed": True,
        "slot_node_id": slot_node_id() or resolve_scout_id(persist=False),
        "host_instance_id": cur_inst,
        "running": running,
        "state": "online" if running else "stopped",
        "resumed_at": _now_iso(),
    }


def stop_slot(*, timeout_sec: float = 15.0) -> dict[str, Any]:
    """Stop the running Scout daemon for this slot and verify process termination."""
    from mino_scout.config import resolve_scout_id
    from mino_scout.service import pid_alive, read_pid

    sid = slot_node_id() or resolve_scout_id(persist=False)
    inst = host_instance_id()
    live = _read_json(slot_status_file())
    pid = int(live.get("pid") or read_pid() or 0)
    if pid <= 0 or not pid_alive(pid):
        return {
            "ok": True,
            "stopped": True,
            "already_stopped": True,
            "slot_node_id": sid,
            "host_instance_id": inst,
            "stopped_at": _now_iso(),
        }
    if pid == os.getpid():
        return {
            "ok": False,
            "stopped": False,
            "error": "cannot_stop_self",
            "slot_node_id": sid,
            "host_instance_id": inst,
        }
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {
            "ok": True,
            "stopped": True,
            "already_stopped": True,
            "slot_node_id": sid,
            "host_instance_id": inst,
            "stopped_at": _now_iso(),
        }
    except OSError as exc:
        return {
            "ok": False,
            "stopped": False,
            "error": f"stop_signal_failed:{exc}",
            "slot_node_id": sid,
            "host_instance_id": inst,
        }
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return {
                "ok": True,
                "stopped": True,
                "pid": pid,
                "slot_node_id": sid,
                "host_instance_id": inst,
                "stopped_at": _now_iso(),
            }
        time.sleep(0.1)
    return {
        "ok": False,
        "stopped": False,
        "error": "stop_timeout",
        "pid": pid,
        "slot_node_id": sid,
        "host_instance_id": inst,
    }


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
        "drain_request_id": str(drain_request_id or ""),
        "acknowledged_at": now_iso if drain_request_id else "",
        "active_tasks": len(active_runs),
        "active_runs": list(active_runs),
        "pending_admissions": max(0, int(pending_admissions)),
        "pending_record_sync": max(0, int(pending_record_sync)),
        "vdevs": vdevs,
        "pid": os.getpid(),
        "updated_at": now_iso,
        "updated_ts": now_ts,
    }
    try:
        _atomic_write_json(slot_status_file(), payload)
    except OSError:
        pass


def read_slot_status(*, records_root: Path | None = None, account_profile: str = "") -> dict[str, Any]:
    from mino_scout.config import resolve_scout_id
    from mino_scout.service import pid_alive, read_pid
    from mino_scout.runtime.slot_records import records_manifest, resolve_records_root

    live = _read_json(slot_status_file())
    cur_inst = host_instance_id()
    live_inst = str(live.get("host_instance_id") or "").strip()
    if cur_inst and live_inst and live_inst != cur_inst:
        live = {}
    pid = int(live.get("pid") or read_pid() or 0)
    running = pid_alive(pid) if pid > 0 else False
    draining = is_draining()

    if running:
        if is_standby():
            state = "standby"
        elif draining or live.get("state") == "draining":
            state = "draining"
        else:
            state = str(live.get("state") or "online")
        active_tasks = int(live.get("active_tasks") or 0)
        active_runs = list(live.get("active_runs") or [])
        pending_admissions = int(live.get("pending_admissions") or 0)
        pending_record_sync = int(live.get("pending_record_sync") or 0)
        vdevs = list(live.get("vdevs") or [])
    else:
        state = "standby" if is_standby() else "stopped"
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
    manifest = records_manifest(resolved_root, account_profile=resolved_profile)
    return {
        "ok": True,
        "slot_node_id": slot_node_id() or str(live.get("slot_node_id") or "") or resolve_scout_id(persist=False),
        "slot_managed": slot_managed() or bool(live.get("slot_managed")),
        "slot_role": slot_role(),
        "slot_generation": slot_generation() or int(live.get("slot_generation") or 0),
        "host_instance_id": cur_inst or str(live.get("host_instance_id") or ""),
        "image_digest": vm_image_digest() or str(live.get("image_digest") or ""),
        "running": running,
        "pid": pid if running else 0,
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


def wait_for_drain(*, timeout_sec: float = 900.0, poll_sec: float = 0.5, max_status_age_sec: float = 30.0) -> dict[str, Any]:
    """Request drain and wait for a fresh, instance-matched receipt with 0 active/admitting/pending-sync work."""
    from mino_scout.service import pid_alive, read_pid

    req = request_drain(reason="cli_drain")
    req_id = str(req["drain_request_id"])
    req_ts = float(req["requested_ts"])
    req_inst = str(req.get("host_instance_id") or "").strip()
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    last_reason = "awaiting_live_receipt"
    while True:
        live = _read_json(slot_status_file())
        live_pid = int(live.get("pid") or 0)
        file_pid = int(read_pid() or 0)
        pid = live_pid or file_pid
        running = pid_alive(pid) if pid > 0 else False
        if not running:
            return {
                "ok": True,
                "drained": True,
                "drain_request_id": req_id,
                "remaining_active": 0,
                "pending_admissions": 0,
                "pending_record_sync": 0,
                "state": "stopped",
                "slot_node_id": req["slot_node_id"],
                "host_instance_id": req_inst,
                "drained_at": _now_iso(),
            }
        # Running daemon MUST produce a fresh, instance-matched receipt acknowledging this exact drain request.
        live_inst = str(live.get("host_instance_id") or "").strip()
        live_req_id = str(live.get("drain_request_id") or "").strip()
        live_updated = float(live.get("updated_ts") or 0.0)
        now_ts = time.time()
        active_tasks = int(live.get("active_tasks") or 0)
        pending_admissions = int(live.get("pending_admissions") or 0)
        pending_record_sync = int(live.get("pending_record_sync") or 0)
        state = str(live.get("state") or "")
        registered = bool(live.get("registered"))
        drain_announced = bool(live.get("drain_announced"))

        if not live:
            last_reason = "slot_status_missing"
        elif req_inst and live_inst != req_inst:
            last_reason = "slot_status_instance_mismatch"
        elif live_req_id != req_id:
            last_reason = "drain_not_acknowledged"
        elif live_updated < req_ts - 1.0 or (now_ts - live_updated) > max_status_age_sec:
            last_reason = "slot_status_stale"
        elif active_tasks > 0:
            last_reason = "active_tasks_remaining"
        elif pending_admissions > 0:
            last_reason = "pending_admissions_remaining"
        elif pending_record_sync > 0:
            last_reason = "pending_record_sync_remaining"
        elif state != "draining" or (registered and not drain_announced):
            last_reason = "drain_not_announced"
        else:
            return {
                "ok": True,
                "drained": True,
                "drain_request_id": req_id,
                "drain_announced": drain_announced,
                "registered": registered,
                "remaining_active": 0,
                "pending_admissions": 0,
                "pending_record_sync": 0,
                "process_generation": str(live.get("process_generation") or ""),
                "acknowledged_at": str(live.get("acknowledged_at") or live.get("updated_at") or ""),
                "state": "draining",
                "slot_node_id": req["slot_node_id"],
                "host_instance_id": req_inst,
                "drained_at": _now_iso(),
            }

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
