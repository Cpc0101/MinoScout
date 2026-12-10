"""Nonblocking per-serial admission for Android work and exclusive IME maintenance."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from threading import Lock


class ImeActivity:
    def __init__(self):
        self._lock = Lock()
        self._users: Counter[str] = Counter()
        self._maintaining: set[str] = set()

    def begin_use(self, serial: str) -> bool:
        with self._lock:
            if serial in self._maintaining:
                return False
            self._users[serial] += 1
            return True

    def end_use(self, serial: str) -> None:
        with self._lock:
            self._users[serial] -= 1
            if self._users[serial] == 0:
                del self._users[serial]

    @contextmanager
    def use(self, serial: str):
        admitted = not serial or self.begin_use(serial)
        try:
            yield admitted
        finally:
            if admitted and serial:
                self.end_use(serial)

    def idle(self, serial: str) -> bool:
        with self._lock:
            return serial not in self._maintaining and not self._users[serial]

    @contextmanager
    def maintain(self, serial: str):
        with self._lock:
            admitted = serial not in self._maintaining and not self._users[serial]
            if admitted:
                self._maintaining.add(serial)
        try:
            yield admitted
        finally:
            if admitted:
                with self._lock:
                    self._maintaining.remove(serial)


activity = ImeActivity()
