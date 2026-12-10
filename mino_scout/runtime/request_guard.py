"""Atomic request identity and run stop latch. Payloads stay in memory only."""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict
from typing import Any

from mino_scout.runtime.execution_boundary import FRAMEWORK_CONFIGS, READS, ui_write, started

RECEIPT_TTL_SEC = 600.0
_REFRESHABLE_AUXILIARY = frozenset({"read_web_target_facts", "screenshot", "probe"})
_UNNUMBERED_READS = _REFRESHABLE_AUXILIARY | {
    "hierarchy", "node.tools", "node.log_tail", "get_app_version", "get_foreground_app", "mobile_network_read",
}
_NUMBERED_READS = READS | _UNNUMBERED_READS | {
    "node.config_export", "node.tool_task_get", "plugin.gmail.fetch_otp",
}
_HOST_AUXILIARY = frozenset({
    "node.stop", "node.restart", "stop", "restart", "node.sleep", "node.wake",
    "node.plugin_install", "node.plugin_remove", "node.plugin_config",
    "node.config_import", "node.tool_task_submit", "plugin.bot.send",
})


def device_write(capability_id: str) -> bool:
    return capability_id != "close_web_v5" and (ui_write(capability_id) or capability_id in FRAMEWORK_CONFIGS)


def _is_numbered_auxiliary(req) -> bool:
    cap = req.capability_id
    if cap in _NUMBERED_READS:
        return True
    if cap in _HOST_AUXILIARY:
        return req.run_id == "" and req.sn == ""
    return (isinstance(req.run_id, str) and bool(req.run_id.strip())
            and (cap == "cancel_run" or (cap == "close_web_v5" and req.device_hint.get("execution_mode") == "v5")))


def _key(req, *, numbered_auxiliary=False):
    if type(req.step_idx) is not int:
        return None
    if req.step_idx > 0:
        return req.run_id, req.step_idx, None
    if req.step_idx == -1 and req.capability_id in _UNNUMBERED_READS:
        return req.run_id, -1, (req.capability_id, req.sn, req.device_id, req.platform)
    if req.step_idx < -1 and numbered_auxiliary and _is_numbered_auxiliary(req):
        return req.run_id, req.step_idx, None
    return None


def _same(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(value, right[key]) for key, value in left.items())
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


class RequestGuard:
    def __init__(self, *, ttl=RECEIPT_TTL_SEC, clock=time.monotonic):
        self.lock = threading.RLock()
        self.requests: dict[tuple, dict] = {}
        self.runs: dict[str, dict] = {}
        self._active: dict[str, set[tuple]] = {}
        self._ttl, self._clock = ttl, clock
        self._expiry = deque()
        # Process-lifetime, automatically unlinked SQLite file. Archive only action
        # identities and stop evidence; parameters/results never leave memory.
        self._archive = None
        self._archive_full = False
        self._latches_unavailable = False

    def _archived(self, key):
        if self._archive is None or key is None or key[2] is not None:
            return None
        try:
            row = self._archive.execute("SELECT sn, device_write, proven, boundary FROM retired WHERE run=? AND step=?",
                                        (key[0], str(key[1]))).fetchone()
        except sqlite3.Error:
            self._archive_full = self._latches_unavailable = True
            return None
        return None if row is None else dict(expired=True, sn=row[0], device_write=bool(row[1]),
                                             completion_proven=bool(row[2]), completion_boundary=row[3])

    def _history(self):
        if self._archive is None:
            db = sqlite3.connect("", isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA cache_size=-512")
            db.execute("PRAGMA max_page_count=32768")
            db.execute("CREATE TABLE retired (run TEXT, step TEXT, sn TEXT, device_write INTEGER, proven INTEGER, boundary TEXT, PRIMARY KEY(run,step)) WITHOUT ROWID")
            db.execute("CREATE TABLE latches (run TEXT PRIMARY KEY, state TEXT NOT NULL) WITHOUT ROWID")
            self._archive = db
        return self._archive

    def _archive_entry(self, key, entry):
        self._history().execute("INSERT INTO retired VALUES (?,?,?,?,?,?)", (
            key[0], str(key[1]), entry["sn"], entry["device_write"], entry.get("completion_proven", False),
            entry.get("completion_boundary", "unknown")))

    def begin(self, req, *, numbered_auxiliary=False) -> tuple[str, Any]:
        """Numbered device steps are positive, with separate opt-in for wire auxiliaries."""
        key = _key(req, numbered_auxiliary=numbered_auxiliary)
        if key is None:
            return "request_index_invalid", None
        content = asdict(req)
        refresh = (req.step_idx < 0 and req.capability_id in _REFRESHABLE_AUXILIARY) or req.step_idx == -1
        with self.lock:
            self._expire(self._clock())
            old = self.requests.get(key) or self._archived(key)
            if old is not None:
                if old.get("expired"):
                    return "request_receipt_expired", None
                if not _same(old["content"], content):
                    return "request_key_conflict", None
                if not old["done"] or refresh and old["worker_active"]:
                    return "request_inflight", old["ticket"]
                if not refresh:
                    return "cached", copy.deepcopy(old["result"])
            if self._archive_full and key[2] is None:
                return "request_history_capacity", None
            if req.step_idx > 0 and (req.device_hint.get("execution_mode") == "v5" or device_write(req.capability_id)):
                if any(active_key[1] > 0
                       and (req.device_hint.get("execution_mode") == "v5"
                            or device_write(self.requests[active_key]["capability_id"]))
                       for active_key in self._active.get(req.run_id, ())):
                    return "request_inflight", None
            ticket = object()
            self.requests[key] = {"content": content, "done": False, "worker_active": True, "ticket": ticket,
                                  "refresh": refresh, "sn": req.sn, "capability_id": req.capability_id,
                                  "device_write": req.step_idx > 0 and device_write(req.capability_id)}
            self._active.setdefault(req.run_id, set()).add(key)
            return "new", ticket

    def expire(self) -> None:
        with self.lock:
            self._expire(self._clock())

    def _expire(self, now: float) -> None:
        while self._expiry and self._expiry[0][0] <= now:
            _, key, ticket = self._expiry.popleft()
            entry = self.requests.get(key)
            if entry is None or entry.get("ticket") is not ticket or entry["worker_active"]:
                continue
            if key[2] is not None:
                # Unnumbered legacy scopes can only ever run allowlisted reads.
                self.requests.pop(key)
                continue
            # An expired numbered identity is still reserved. Never let TTL
            # turn the absence of a receipt into permission to replay a write.
            try:
                if self._archive_full:
                    raise sqlite3.OperationalError("archive capacity")
                self._archive_entry(key, entry)
                del self.requests[key]
            except sqlite3.Error:
                # Deny new numbered work rather than replaying an unarchived write.
                self._archive_full = True
                proof = {k: entry[k] for k in ("sn", "device_write", "completion_proven", "completion_boundary") if k in entry}
                self.requests[key] = {"expired": True, "done": True, "worker_active": False, **proof}

    def active_requests(self, run_id: str) -> list[dict]:
        """Bounded admission evidence, never request parameters or credentials."""
        with self.lock:
            return [{"action_ref": {"run_id": key[0], "step_idx": key[1]},
                     "capability_id": entry["capability_id"],
                     "effect_class": "write" if entry["device_write"] else "read"}
                    for key in tuple(self._active.get(run_id, ()))[:16]
                    for entry in (self.requests[key],)]

    def same_write_active(self, req, ticket) -> bool:
        with self.lock:
            entry = self.requests.get(_key(req))
            return bool(req.step_idx > 0 and device_write(req.capability_id) and entry
                        and entry.get("ticket") is ticket and entry.get("worker_active")
                        and _same(entry["content"], asdict(req)))

    def finish(self, req, result, *, ticket, seal=False, worker_done=True, numbered_auxiliary=False) -> None:
        with self.lock:
            key = _key(req, numbered_auxiliary=numbered_auxiliary)
            entry = self.requests.get(key)
            # A timed-out or already replaced read's late completion cannot
            # publish on the new use of the same refreshable key.
            if entry is None or entry.get("ticket") is not ticket:
                return
            if worker_done:
                entry["worker_active"] = False
                active = self._active.get(req.run_id)
                if active is not None:
                    active.discard(key)
                    if not active:
                        self._active.pop(req.run_id)
                boundary = started(result.raw_response)
                status = str(getattr(result.status, "value", result.status))
                entry["completion_proven"] = entry.get("completion_proven") is True or boundary == "no" or (boundary == "yes" and status == "pass")
                entry["completion_boundary"] = boundary
                if not entry.get("expiry_scheduled"):
                    entry["expiry_scheduled"] = True
                    self._expiry.append((self._clock() + self._ttl, key, ticket))
            if entry.get("sealed"):
                # 晚结果只证明 worker 已返回，不能替换已返回的超时结论。
                entry["late_status"] = str(getattr(result.status, "value", result.status))
                return
            entry.update(done=True, result=None if entry["refresh"] else copy.deepcopy(result), sealed=seal)

    def active(self, run_id: str) -> bool:
        with self.lock:
            return any(key[1] > 0 for key in self._active.get(run_id, ()))

    def stop(self, run_id: str, reason: str, action_ref: dict, *, terminal=False) -> dict:
        with self.lock:
            state = self.stopped(run_id) or {"state": "running"}
            if state["state"] == "running":
                state.update(state="write_stopped", reason_code=reason, action_ref=action_ref)
            if terminal:
                state["state"] = "terminal"
            if run_id not in self.runs and len(self.runs) >= 512:
                oldest = next(iter(self.runs))
                try:
                    self._history().execute("INSERT OR REPLACE INTO latches VALUES (?,?)",
                                            (oldest, json.dumps(self.runs[oldest])))
                except sqlite3.Error:
                    # No future write may rely on the absence of a stop latch we could not preserve.
                    self._latches_unavailable = self._archive_full = True
                del self.runs[oldest]
            self.runs[run_id] = state
            return dict(state)

    def stopped(self, run_id: str) -> dict:
        with self.lock:
            if run_id in self.runs:
                return dict(self.runs[run_id])
            if self._archive is not None:
                try:
                    row = self._archive.execute("SELECT state FROM latches WHERE run=?", (run_id,)).fetchone()
                except sqlite3.Error:
                    self._latches_unavailable = self._archive_full = True
                else:
                    if row:
                        return json.loads(row[0])
            if self._latches_unavailable:
                return {"state": "write_stopped", "reason_code": "request_history_capacity", "action_ref": {}}
            return {}

    def owns(self, run_id, step_idx) -> bool:
        with self.lock:
            return type(step_idx) is int and step_idx > 0 and ((run_id, step_idx, None) in self.requests or self._archived((run_id, step_idx, None)) is not None)

    def stop_evidence(self, run_id, step_idx, sn):
        """Seal the old run; never reset its verdict, identity cache or stop latch."""
        with self.lock:
            key = (run_id, step_idx, None)
            entry = (self.requests.get(key) or self._archived(key)) if type(step_idx) is int and step_idx > 0 else None
            if not entry or not entry.get("device_write") or entry.get("sn") != sn:
                return {"stop_confirmed": False, "reason_code": "action_evidence_missing"}
            self.stop(run_id, "recovery_review", {}, terminal=True)
            active = any(self.requests[key]["capability_id"] != "write_stop_status"
                         for key in self._active.get(run_id, ()))
            confirmed = not active and entry.get("completion_proven") is True
            return {"stop_confirmed": confirmed, "reason_code": "worker_completed" if confirmed else "stop_unconfirmed",
                    "completion_boundary": entry.get("completion_boundary", "unknown"),
                    "worker_active": active, "action_present": True}
