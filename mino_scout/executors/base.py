from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Protocol, runtime_checkable

from mino_scout.schemas import EventResult, EventStatus, PlanEvent


@dataclass
class DeviceRef:

    sn: str
    platform: str = ""
    adb_serial: str = ""
    udid: str = ""
    password: str = ""
    model: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_web(self) -> bool:
        from mino_scout.platform.web.playwright_hub import is_web_slot

        return is_web_slot(self.sn, self.platform)

    @property
    def compatible_executors(self) -> frozenset[str]:
        if self.is_web:
            return frozenset({"playwright"})
        plat = str(self.platform or "").strip().lower()
        if plat == "api":
            return frozenset({"api"})
        if plat == "mac":
            return frozenset({"mac"})
        if plat == "win":
            return frozenset({"win"})
        if plat == "android":
            return frozenset({"adb"})
        if plat == "ios":
            return frozenset({"ios_wda"})
        return frozenset()


@dataclass
class ExecutorContext:

    device: DeviceRef
    run_id: str = ""
    step_idx: int = -1

    shared: dict[str, Any] = field(default_factory=dict)

    selected_impl: Optional[dict[str, Any]] = None


@runtime_checkable
class Executor(Protocol):

    id: str

    def supports(self, capability_id: str, low_level: Optional[dict[str, Any]] = None) -> bool:
        ...

    def execute(self, event: PlanEvent, ctx: ExecutorContext) -> EventResult:
        ...


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


_now_iso = now_iso


def make_event_result(
    event: PlanEvent,
    *,
    status: EventStatus,
    executor_used: str,
    started_at: str,
    elapsed_ms: int,
    summary: str = "",
    error: str = "",
    vlm_meta: Optional[dict[str, Any]] = None,
    screenshot_path: str = "",
    raw_response: Optional[dict[str, Any]] = None,
    attempts: Optional[list[dict[str, Any]]] = None,
) -> EventResult:
    from mino_scout.runtime.secret_redaction import sanitize
    return EventResult(
        seq=event.seq,
        capability_id=event.capability_id,
        event_kind=event.event_kind or event.capability_id,
        status=status,
        executor_used=executor_used,
        elapsed_ms=elapsed_ms,
        summary=sanitize(summary),
        error=sanitize(error),
        ai_reasoning=event.ai_reasoning or "",
        plan_event=sanitize(event.model_dump(exclude_none=True)),
        vlm_meta=vlm_meta or {},
        screenshot_path=screenshot_path,
        raw_response=sanitize(raw_response or {}),
        started_at=started_at,
        finished_at=now_iso(),
        attempts=attempts or [],
    )
