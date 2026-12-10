"""Parent-owned per-device exclusion; diagnostics never turn an unknown write into success."""
from __future__ import annotations

from threading import Lock

from mino_scout.platform.android.ime_activity import activity as ime_activity


class DeviceActivity:
    def __init__(self, capacity: int = 256, *, ime=True):
        self._capacity = capacity
        self._ime = ime
        self._lock = Lock()
        self._claims: dict[str, DeviceClaim] = {}

    def claim(self, serial: str, *, observation=False) -> DeviceClaim | None:
        with self._lock:
            previous = self._claims.get(serial)
            if previous is not None:
                if not observation or not previous.isolated or previous.observing:
                    return None
                previous.observing = True
                claim = DeviceClaim(self, serial)
                claim.previous = previous
                # Proof must precede the observation, not merely its completion.
                claim.can_recover = previous.stopped and previous.done and not previous.backend_state()[0]
                return claim
            if not serial or len(self._claims) >= self._capacity or (self._ime and not ime_activity.begin_use(serial)):
                return None
            claim = DeviceClaim(self, serial)
            self._claims[serial] = claim
            return claim

    def _release_locked(self, claim):
        if self._claims.get(claim.serial) is claim:
            del self._claims[claim.serial]
            if self._ime:
                ime_activity.end_use(claim.serial)


class DeviceClaim:
    def __init__(self, activity: DeviceActivity, serial: str):
        self._activity = activity
        self.serial = serial
        self._finished: set[str] = set()
        self.isolated = self.stopped = self.observing = False
        self.previous = None
        self.can_recover = False
        self.observed = False
        self.backend_state = lambda: (False, False)

    @property
    def done(self):
        return len(self._finished) == 2

    def settle(self, *, isolated: bool, stopped=False, backend_state=None) -> None:
        self._finish({"caller", "worker"}, isolated, stopped, backend_state=backend_state)

    def caller_finished(self, *, isolated: bool = False) -> None:
        self._finish({"caller"}, isolated, False)

    def worker_finished(self, *, isolated: bool = False, stopped=True, observed=False) -> None:
        self._finish({"worker"}, isolated, stopped, observed)

    def _finish(self, sides, isolated, stopped, observed=False, *, backend_state=None):
        with self._activity._lock:
            if backend_state is not None:
                self.backend_state = backend_state
            self.isolated |= isolated
            self.stopped |= stopped
            self.observed |= observed
            self._finished.update(sides)
            if self.done:
                if self.previous is not None:
                    self.previous.observing = False
                    if self.can_recover and self.observed and not self.isolated and not any(self.previous.backend_state()):
                        self._activity._release_locked(self.previous)
                elif not self.isolated and not self.observing:
                    self._activity._release_locked(self)


def native_key(platform, device_id, hint):
    if platform in {"mac", "win"}:
        return platform
    if platform == "ios":
        identity = str((hint or {}).get("udid") or device_id or "").strip().lower().replace("-", "")
        return "ios:" + identity if identity else ""
    return ""


activity = DeviceActivity()
native_activity = DeviceActivity(ime=False)
