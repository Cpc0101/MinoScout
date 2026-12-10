"""The Scout parent owns each Android serial until execution is settled."""
from __future__ import annotations

from threading import Lock

from mino_scout.platform.android.ime_activity import activity as ime_activity


class DeviceActivity:
    def __init__(self, capacity: int = 256):
        self._capacity = capacity
        self._lock = Lock()
        self._claims: dict[str, DeviceClaim] = {}

    def claim(self, serial: str) -> DeviceClaim | None:
        with self._lock:
            if not serial or serial in self._claims or len(self._claims) >= self._capacity:
                return None
            if not ime_activity.begin_use(serial):
                return None
            claim = DeviceClaim(self, serial)
            self._claims[serial] = claim
            return claim

    def release(self, claim: DeviceClaim) -> None:
        with self._lock:
            if self._claims.get(claim.serial) is claim:
                del self._claims[claim.serial]
                ime_activity.end_use(claim.serial)


class DeviceClaim:
    def __init__(self, activity: DeviceActivity, serial: str):
        self._activity = activity
        self.serial = serial
        self._lock = Lock()
        self._finished: set[str] = set()
        self._isolated = False

    def settle(self, *, isolated: bool) -> None:
        """A script monitor owns both sides of the claim."""
        self._finish({"caller", "worker"}, isolated)

    def caller_finished(self, *, isolated: bool = False) -> None:
        self._finish({"caller"}, isolated)

    def worker_finished(self, *, isolated: bool = False) -> None:
        self._finish({"worker"}, isolated)

    def _finish(self, sides: set[str], isolated: bool) -> None:
        with self._lock:
            self._isolated |= isolated
            self._finished.update(sides)
            if not self._isolated and len(self._finished) == 2:
                self._activity.release(self)


activity = DeviceActivity()
