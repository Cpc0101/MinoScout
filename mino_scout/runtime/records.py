"""Durable execution evidence. Only summaries leave Scout without a record read request.

Each account has a records root; task ids are directory names, never caller paths.
SQLite transactions atomically publish events, status and the summary outbox.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from mino_scout.runtime.record_pending import PendingIndex

TERMINAL = frozenset({"pass", "fail", "blocked", "declined", "skipped", "cancelled", "interrupted"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}\Z")
_EVENT_ARTIFACT = re.compile(r"e_([1-9][0-9]{0,18})_([0-9a-f]{64})\Z")
_SECRETS = frozenset({"password", "passwd", "otp", "otp_code", "token", "api_key", "secret", "secret_value", "authorization", "access_token", "refresh_token", "cookie", "cookies", "credential", "storage_state", "session_storage"})


class _Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def identifier(value: Any) -> str:
    value = str(value or "")
    if not _ID.fullmatch(value) or ".." in value:
        raise ValueError("record_id_invalid")
    return value


def handoff_folders(*roots: Path | None):
    """A handoff cannot discard a shard just because it is shadowed during ordinary lookups."""
    seen = set()
    for root in roots:
        if root is None or not root.exists():
            continue
        for folder in sorted(root.iterdir()):
            if folder.name.startswith(".") or not (folder.is_dir() or folder.is_symlink()):
                continue
            key = identifier(unquote(folder.name))
            if folder.is_symlink() or folder.name != quote(key, safe="-_."):
                raise ValueError(f"record_task_path_invalid:{folder.name}")
            if key in seen:
                raise ValueError(f"record_task_root_conflict:{key}")
            seen.add(key)
            yield key, folder


# Quarantined and temporarily unindexed versions are not durable ACKs.
UNCONFIRMED_RECORDS = "SELECT attempt_id FROM outbox UNION SELECT attempt_id FROM attempts WHERE acked_version < summary_version"


def scrub(value: Any) -> Any:
    from mino_scout.runtime.secret_redaction import remember, sanitize
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in _SECRETS:
                if isinstance(item, str):
                    remember(item)
                elif isinstance(item, dict):
                    for secret in item.values():
                        if isinstance(secret, str):
                            remember(secret)
                out[str(key)] = "[REDACTED]"
            else:
                out[str(key)] = scrub(item)
        return sanitize(out)
    if isinstance(value, (tuple, list)):
        return [scrub(item) for item in value]
    if isinstance(value, str):
        # Git/HTTP URLs must never archive embedded credentials or token queries.
        value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", value)
        value = re.sub(r"(?i)([?&](?:token|access_token|api_key|password|x-amz-signature|x-amz-credential|x-amz-security-token)=)[^&\s]+", r"\1[REDACTED]", value)
        return sanitize(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _json(value: Any) -> str:
    return json.dumps(scrub(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _wire_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _event_ref(task_id, attempt_id, seq, encoded):
    digest = hashlib.sha256(encoded).hexdigest()
    key = hashlib.sha256(f"{task_id}\0{attempt_id}\0{digest}".encode()).hexdigest()
    return {"artifact_id": f"e_{seq}_{key}", "mime": "application/json", "mime_type": "application/json",
            "size": len(encoded), "sha256": digest, "detail_in_artifact": True}


class RecordStore:
    def __init__(self, root: Path, *, legacy_root: Path | None = None):
        self.legacy_root = Path(legacy_root).resolve() if legacy_root else None
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._pending_index = PendingIndex(self.root)
        self._pending_seed_lock = threading.Lock()
        self._pending_seeded = False
        self._pending_seed_retry = deque()

    def _folder(self, task_id: str) -> Path:
        # Keep wire ids opaque; ':' in legacy session/task ids is not a Windows path character.
        folder = self.root / quote(identifier(task_id), safe="-_.")
        if not folder.exists() and self.legacy_root is not None:
            legacy = self.legacy_root / folder.name
            if (legacy / "records.sqlite3").is_file():
                folder = legacy
        if folder.is_symlink():
            raise ValueError("record_path_invalid")
        return folder

    def _folders(self):
        folders = {p.name: p for p in self.legacy_root.iterdir()} if self.legacy_root and self.legacy_root.is_dir() else {}
        folders.update({p.name: p for p in self.root.iterdir()})
        return sorted(folders.values(), key=lambda p: unquote(p.name))

    def _db(self, task_id: str, *, create: bool = False, expected_store_id: str = "", query_only=False, timeout=10):
        folder = self._folder(task_id)
        path = folder / "records.sqlite3"
        if expected_store_id and not path.is_file():
            raise ValueError("record_store_changed")
        if not create and not path.is_file():
            raise FileNotFoundError("record_missing")
        if path.is_symlink():
            raise ValueError("record_path_invalid")
        if query_only:
            db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout, factory=_Connection)
        else:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            db = sqlite3.connect(path, timeout=timeout, factory=_Connection)
        db.row_factory = sqlite3.Row
        try:
            if query_only:
                # A reader must not checkpoint an abandoned writer's WAL when it closes.
                flag = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
                if flag is None:
                    raise RuntimeError("record_query_only_unavailable")
                db.setconfig(flag, True)
                db.execute("PRAGMA query_only=ON")
            else:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
            if expected_store_id and self._store_identity(db) != expected_store_id:
                raise ValueError("record_store_changed")
        except BaseException:
            db.close()
            raise
        if create:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL,
                    metadata TEXT NOT NULL, state TEXT NOT NULL, reason_code TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, started_at REAL,
                    finished_at REAL, seq INTEGER NOT NULL DEFAULT 0,
                    summary_version INTEGER NOT NULL DEFAULT 1, acked_version INTEGER NOT NULL DEFAULT 0,
                    cancel_requested INTEGER NOT NULL DEFAULT 0, resource_isolated INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS events (
                    attempt_id TEXT NOT NULL, seq INTEGER NOT NULL, timestamp REAL NOT NULL,
                    type TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(attempt_id,seq)
                );
                CREATE INDEX IF NOT EXISTS events_by_type ON events(attempt_id,type,seq);
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL,
                    mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, filename TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    attempt_id TEXT PRIMARY KEY, version INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS preaccept_cancels (
                    attempt_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, owner_user_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS record_store_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), store_id TEXT NOT NULL
                );
            ''')
        return db

    @staticmethod
    def _store_identity(db):
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='record_store_identity' AND type='table'").fetchone()
        row = db.execute("SELECT store_id FROM record_store_identity WHERE singleton=1").fetchone() if table else None
        return row["store_id"] if row is not None else None

    def admission_store_id(self, task_id: str) -> str:
        with self._db(task_id, create=True) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO record_store_identity VALUES(1,?)", (uuid.uuid4().hex,))
            return db.execute("SELECT store_id FROM record_store_identity WHERE singleton=1").fetchone()[0]

    def existing(self, task_id: str, attempt_id: str, payload_hash: str, *, expected_store_id: str = ""):
        """Return a durable receipt before revalidating mutable external inputs."""
        try:
            with self._db(task_id, expected_store_id=expected_store_id) as db:
                row = self._row(db, attempt_id)
                if row["payload_hash"] != payload_hash:
                    raise ValueError("attempt_parameters_conflict")
                return self._summary(db, task_id, row)
        except FileNotFoundError:
            return None

    def create(self, task_id: str, attempt_id: str, metadata: dict, payload_hash: str, *, expected_store_id: str = "") -> tuple[dict, bool]:
        identifier(attempt_id)
        with self._db(task_id, create=True, expected_store_id=expected_store_id) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if old:
                if old["payload_hash"] != payload_hash:
                    raise ValueError("attempt_parameters_conflict")
                return self._summary(db, task_id, old), False
            if db.execute("SELECT 1 FROM preaccept_cancels WHERE attempt_id=?", (attempt_id,)).fetchone():
                raise ValueError("attempt_cancelled_before_accept")
            db.execute("INSERT INTO attempts(attempt_id,payload_hash,metadata,state,created_at) VALUES(?,?,?,'accepted',?)",
                       (attempt_id, payload_hash, _json(metadata), time.time()))
            self._append(db, attempt_id, "run/accepted", {"task_id": task_id, "attempt_id": attempt_id})
            summary = self._publish(db, task_id, attempt_id)
            return summary, True

    def preaccept_cancel(self, task_id: str, attempt_id: str, session_id: str, owner: str, *, expected_store_id: str = "") -> bool:
        identifier(attempt_id)
        identifier(session_id)
        with self._db(task_id, create=True, expected_store_id=expected_store_id) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO preaccept_cancels VALUES(?,?,?)", (attempt_id, session_id, owner))
            return self._preaccept_cancelled(db, attempt_id, session_id, owner)

    def preaccept_cancelled(self, task_id: str, attempt_id: str, session_id: str, owner: str, *, expected_store_id: str = "") -> bool:
        try:
            with self._db(task_id, expected_store_id=expected_store_id) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='preaccept_cancels'").fetchone():
                    return False
                return self._preaccept_cancelled(db, attempt_id, session_id, owner)
        except FileNotFoundError:
            return False

    @staticmethod
    def _preaccept_cancelled(db, attempt_id: str, session_id: str, owner: str) -> bool:
        row = db.execute("SELECT session_id,owner_user_id FROM preaccept_cancels WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            return False
        if tuple(row) != (session_id, owner):
            raise ValueError("attempt_parameters_conflict")
        return True

    def _row(self, db, attempt_id):
        row = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (identifier(attempt_id),)).fetchone()
        if row is None:
            raise FileNotFoundError("record_missing")
        return row

    def _append(self, db, attempt_id, event_type, data):
        row = self._row(db, attempt_id)
        seq = row["seq"] + 1
        db.execute("INSERT INTO events VALUES(?,?,?,?,?)", (attempt_id, seq, time.time(), event_type, _json(data)))
        db.execute("UPDATE attempts SET seq=?,summary_version=summary_version+1 WHERE attempt_id=?", (seq, attempt_id))
        if event_type == 'tool/result':
            metadata = json.loads(row['metadata'])
            if not metadata.get('first_unknown_write'):
                from mino_scout.runtime.write_failure_origin import origin
                first = origin(event_type, data, seq, metadata)
                if first:
                    metadata['first_unknown_write'] = first
                    db.execute('UPDATE attempts SET metadata=? WHERE attempt_id=?', (_json(metadata), attempt_id))
        if event_type.startswith("network/") and data.get("request_id"):
            from mino_scout.runtime.network_records import update
            update(db, attempt_id, seq, data)
        if event_type == "flow/phase":
            from mino_scout.runtime.flow_progress import tables
            tables(db)
            db.execute('INSERT OR REPLACE INTO flow_phases VALUES(?,?,?,?)',
                       (attempt_id, data['logical_key'], data['name'], _json(data)))
        return seq

    def _summary(self, db, task_id, row):
        meta = json.loads(row["metadata"])
        counts = {"total": 0, "pass": 0, "fail": 0, "unknown": 0}
        for (data,) in db.execute("SELECT data FROM events WHERE attempt_id=? AND type='assertion/result'", (row["attempt_id"],)):
            status = json.loads(data).get("status")
            counts["total"] += 1
            counts[status if status in {"pass", "fail"} else "unknown"] += 1
        state = row["state"]
        status = {"accepted": "queued", "interrupted": "blocked"}.get(state, state)
        public_state = "interrupted" if state == "interrupted" else "completed" if state in TERMINAL else state
        if row["cancel_requested"] and state not in TERMINAL:
            public_state = "cancel_requested"
        debug = {}
        if meta.get("execution_kind") == "debug":
            from mino_scout.runtime.debug_commands import projection
            now = time.time()
            command = projection(db, row["attempt_id"], now=now)
            age = int(max(0, (row["finished_at"] or now) - row["started_at"]) * 1000) if row["started_at"] else 0
            debug = {"session_state": "closed" if state in TERMINAL else "closing" if row["cancel_requested"] or meta.get("debug_state") == "closing" else
                "executing" if command and command["state"] == "running" else "queued" if command and command["state"] == "queued" else
                "ready" if state == "running" and meta.get("debug_state") in {"ready", "executing", "write_stopped"} else "starting", "session_age_ms": age, "command": command,
                "active_command": command if command and command["state"] in {"queued", "running"} else None}
            debug["debug_state"] = "write_stopped" if debug["session_state"] == "ready" and command and command["result"].get("write_stopped") else debug["session_state"]
        from mino_scout.runtime.flow_progress import project
        return {"phases": project(db, row["attempt_id"]), "task_id": task_id, "attempt_id": row["attempt_id"],
                **{k: meta.get(k, "") for k in ("run_id", "session_id", "case_id", "node_id", "sn", "platform", "owner_user_id", "revision", "script_path")},
                "state": public_state, "status": status, "reason_code": row["reason_code"],
                "summary": row["summary"], "summary_version": row["summary_version"],
                "last_event_seq": row["seq"], "created_at": _timestamp(row["created_at"]), "started_at": _timestamp(row["started_at"]),
                "finished_at": _timestamp(row["finished_at"]), "sealed": state in TERMINAL,
                "resource_isolated": bool(row["resource_isolated"]), "assertions": counts,
                "detail_availability": "available", "failure_stage": meta.get("failure_stage", ""),
                "elapsed_ms": int(max(0, (row["finished_at"] or time.time()) - row["started_at"]) * 1000) if row["started_at"] else 0,
                "run_purpose": meta.get("run_purpose", "unclassified"),
                **{k: meta[k] for k in ("native_result", "execution_kind", "workspace", "execution_workspace", "source_workspace", "output_workspace", "debug_state", "debug_last_command", "workspace_hash", "debug_origin", "debug_origin_matched", "first_unknown_write") if k in meta},
                "execution_started": meta.get("execution_started", "unknown" if meta.get("execution_kind") == "debug" else "no"),
                **{key: meta[key] for key in ("execution_stopped", "browser_closed", "scout_process_generation", "dynamic_account_proof") if key in meta},
                **({"record_store_id": meta["record_store_id"]} if meta.get("record_store_id") else {}),
                **({"otp_wait": meta["otp_wait"]} if "otp_wait" in meta else {}),
                "data_outputs": meta.get("data_outputs", {}), "data_missing": meta.get("data_missing", []),
                "tested_build": meta.get("tested_build", ""),
                "accepted_differences": meta.get("accepted_differences", []),
                "case_body_started": meta.get("case_body_started", False),
                "execution_evidence": meta.get('execution_evidence', {}),
                "contract_hash": meta.get('contract_hash', ''), "source_text_hash": meta.get('source_text_hash', ''),
                "source_hash": meta.get("source_hash", ""), "source_coverage": meta.get("source_coverage", {}),
                **({"test_report": meta["test_report"]} if "test_report" in meta else {}),
                "cancel_requested": bool(row["cancel_requested"]),
                "sync_state": "acked" if row["acked_version"] >= row["summary_version"] else "pending",
                "record_ref": {"task_id": task_id, "attempt_id": row["attempt_id"], "node_id": meta.get("node_id", "")}, **debug}

    def _publish(self, db, task_id, attempt_id):
        if not db.in_transaction:
            raise RuntimeError("record_publish_requires_transaction")
        summary = self._summary(db, task_id, self._row(db, attempt_id))
        # The shard transaction already owns its write lock. Commit the wakeup before the shard can commit.
        self._pending_index.mark(task_id, attempt_id)
        db.execute("INSERT INTO outbox VALUES(?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET version=excluded.version,payload=excluded.payload",
                   (attempt_id, summary["summary_version"], _json(summary)))
        return summary

    def status(self, task_id, attempt_id, *, expected_store_id=""):
        with self._db(task_id, expected_store_id=expected_store_id) as db:
            db.execute("BEGIN")
            return self._summary(db, task_id, self._row(db, attempt_id))

    def cancelled(self, task_id, attempt_id):
        with self._db(task_id) as db:
            row = db.execute("SELECT cancel_requested FROM attempts WHERE attempt_id=?",
                             (identifier(attempt_id),)).fetchone()
            if row is None:
                raise FileNotFoundError("record_missing")
            return bool(row["cancel_requested"])

    def wait(self, task_id, attempt_id, *, after_version=0, timeout_sec=20, request_id="", terminal_only=False):
        import math
        if type(after_version) is not int or after_version < 0 or type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or not 0 <= timeout_sec <= 30:
            raise ValueError("record_wait_invalid")
        if type(terminal_only) is not bool or terminal_only and not request_id:
            raise ValueError("debug_terminal_wait_requires_request")
        end = time.monotonic() + timeout_sec
        while True:
            if request_id:
                from mino_scout.runtime.debug_commands import status
                result = status(self, task_id, attempt_id, request_id)
                command = result.get("command")
                if command is None:
                    raise ValueError("debug_request_not_found")
            else:
                result, command = self.status(task_id, attempt_id), None
            if after_version > result["summary_version"]:
                raise ValueError("record_wait_cursor_ahead")
            completed = result["sealed"] or bool(command and command["state"] == "completed")
            changed = result["summary_version"] > after_version
            ready = completed or (changed and not terminal_only)
            if ready or time.monotonic() >= end:
                return {**result, "changed": changed, "wait_timed_out": not ready,
                        "next_version": result["summary_version"],
                        **({"terminal_only": True} if terminal_only else {})}
            # Reads close their SQLite snapshot before waiting for the next commit.
            time.sleep(min(0.1, max(0, end - time.monotonic())))

    def metadata(self, task_id, attempt_id, *, expected_store_id=""):
        with self._db(task_id, expected_store_id=expected_store_id) as db:
            return json.loads(self._row(db, attempt_id)["metadata"])

    def script_workspace_gc_safe(self, task_id, attempt_id, owner_user_id, record_store_id, *,
                                 workspace_id=None, checkout_only=False) -> bool:
        """Read-only authority check for deleting one owned source scratch tree."""
        try:
            task_id, attempt_id = identifier(task_id), identifier(attempt_id)
            if (not isinstance(owner_user_id, str) or not owner_user_id
                    or not isinstance(record_store_id, str) or not re.fullmatch(r"[0-9a-f]{32}", record_store_id)):
                return False
            with self._db(task_id, expected_store_id=record_store_id, query_only=True, timeout=0.1) as db:
                db.execute("BEGIN")
                row = self._row(db, attempt_id)
                if row["state"] not in TERMINAL or row["acked_version"] < row["summary_version"]:
                    return False
                if db.execute("SELECT 1 FROM outbox WHERE attempt_id=?", (attempt_id,)).fetchone():
                    return False
                metadata = json.loads(row["metadata"])
                if (metadata.get("owner_user_id") != owner_user_id
                        or self._store_identity(db) != record_store_id
                        or metadata.get("record_store_id") not in (None, "", record_store_id)
                        or metadata.get("first_unknown_write")):
                    return False
                preparation_orphan = (
                    checkout_only and workspace_id and row["state"] == "interrupted"
                    and row["reason_code"] == "scout_restarted"
                    and metadata.get("scratch_checkout") == {"workspace_id": workspace_id, "phase": "preparing"}
                    and not metadata.get("case_body_started")
                    and not db.execute("SELECT 1 FROM events WHERE attempt_id=? AND type IN "
                                       "('tool/call','tool/result','external/callback_intent') LIMIT 1",
                                       (attempt_id,)).fetchone())
                # A preparation crash predates script execution. Only source
                # scratch is disposable; the isolated attempt and its DB stay.
                if not preparation_orphan:
                    from mino_scout.runtime.worker_stop import stopped
                    if (row["resource_isolated"] or metadata.get("execution_started") not in {"no", "yes"}
                            or metadata.get("execution_stopped") is not True
                            or metadata.get("platform") == "web" and metadata.get("browser_closed") is not True
                            or not stopped(metadata.get("worker_process_stop"))):
                        return False
                active_writes = set()
                for event in db.execute(
                        "SELECT type,data FROM events WHERE attempt_id=? AND type IN ('tool/call','tool/result') ORDER BY seq",
                        (attempt_id,)):
                    data = json.loads(event["data"])
                    action_seq = data.get("action_seq")
                    raw = data.get("data") if isinstance(data.get("data"), dict) else {}
                    execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
                    control = raw.get("execution_control") if isinstance(raw.get("execution_control"), dict) else {}
                    if (event["type"] == "tool/result"
                            and (control.get("reason_code") or execution.get("reason_code") or data.get("reason_code"))
                            in {"write_outcome_unknown", "api_write_outcome_unknown"}):
                        return False
                    if event["type"] == "tool/call" and data.get("effect_class") == "write":
                        if type(action_seq) is not int or action_seq < 0 or action_seq in active_writes:
                            return False
                        active_writes.add(action_seq)
                    elif event["type"] == "tool/result" and action_seq in active_writes:
                        active_writes.remove(action_seq)
                    elif event["type"] == "tool/result" and data.get("effect_class") == "write":
                        return False
                return not active_writes
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, json.JSONDecodeError):
            return False

    def update_metadata(self, task_id, attempt_id, changes):
        with self._db(task_id) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            if row["state"] in TERMINAL:
                raise ValueError("record_sealed")
            meta = json.loads(row["metadata"])
            if (meta.get('first_unknown_write') and 'first_unknown_write' in changes
                    and changes['first_unknown_write'] != meta['first_unknown_write']):
                raise ValueError('write_failure_origin_immutable')
            meta.update(scrub(changes))
            db.execute("UPDATE attempts SET metadata=? WHERE attempt_id=?", (_json(meta), attempt_id))
            self._append(db, attempt_id, "run/snapshot", changes)
            self._publish(db, task_id, attempt_id)

    def append(self, task_id, attempt_id, event_type, data):
        with self._db(task_id) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            if row["state"] in TERMINAL:
                raise ValueError("record_sealed")
            if event_type in {"data/bind", "data/missing"}:
                from mino_scout.server_comm.protocol import validate_data_summary
                metadata = json.loads(row["metadata"])
                outputs = dict(metadata.get("data_outputs") or {})
                missing = {item["name"]: item for item in metadata.get("data_missing") or []}
                name = data.get("name")
                if event_type == "data/bind":
                    outputs[name] = data.get("value")
                    missing.pop(name, None)
                else:
                    missing[name] = {key: data[key] for key in ("name", "description", "kind", "attributes") if key in data}
                metadata.update(validate_data_summary({"data_outputs": outputs, "data_missing": list(missing.values())}))
                db.execute("UPDATE attempts SET metadata=? WHERE attempt_id=?", (_json(metadata), attempt_id))
            seq = self._append(db, attempt_id, event_type, data)
            self._publish(db, task_id, attempt_id)
            return seq

    def start(self, task_id, attempt_id):
        with self._db(task_id) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            if row["state"] != "accepted":
                return False
            db.execute("UPDATE attempts SET state='running',started_at=? WHERE attempt_id=?", (time.time(), attempt_id))
            self._append(db, attempt_id, "run/started", {})
            self._publish(db, task_id, attempt_id)
            return True

    def finish(self, task_id, attempt_id, outcome):
        summary = self._finish(task_id, attempt_id, outcome)
        if summary.get("sealed") and summary.get("execution_kind") not in {"debug", "native"}:
            try:
                from mino_scout.runtime.allure_reports import AllureReports
                AllureReports(summary["owner_user_id"]).source(self, task_id, attempt_id)
            except Exception as exc:
                from mino_scout.runtime.postrun_errors import save
                save(summary["owner_user_id"], task_id, attempt_id, "allure_source", type(exc).__name__)
        if summary.get("sealed") and summary.get("execution_kind") not in {"debug", "native"}:
            try:
                from mino_scout.runtime.defect_writeback import enqueue_attempt
                enqueue_attempt(self, summary["owner_user_id"], task_id, attempt_id)
            except Exception as exc:
                # The authenticated daemon recovers enqueue failures from sealed records.
                from mino_scout.runtime.postrun_errors import save
                save(summary["owner_user_id"], task_id, attempt_id, "defect_enqueue", type(exc).__name__)
        return summary

    def _finish(self, task_id, attempt_id, outcome):
        state = str(outcome.get("status") or "fail")
        if state not in TERMINAL:
            state = "fail"
        with self._db(task_id) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            if row["state"] in TERMINAL:
                return self._summary(db, task_id, row)
            metadata = json.loads(row["metadata"])
            from mino_scout.server_comm.protocol import validate_data_summary
            outcome = {**outcome, **validate_data_summary({**metadata, **outcome})}
            metadata.update({key: outcome[key] for key in ("case_body_started", "execution_evidence", "contract_hash", "source_text_hash", "failure_stage", "execution_started", "source_coverage", "execution_stopped", "browser_closed", "data_outputs", "data_missing", "accepted_differences") if key in outcome})
            from mino_scout.runtime.business_report import build_report
            events = [(seq, kind, json.loads(data)) for seq, kind, data in db.execute(
                "SELECT seq,type,data FROM events WHERE attempt_id=? ORDER BY seq", (attempt_id,))]
            from mino_scout.runtime.dynamic_account_proof import certify
            proof = certify(metadata, outcome, events, last_seq=row["seq"])
            if proof is not None:
                metadata["dynamic_account_proof"] = proof
                if proof["external_write"] != "none":
                    outcome["resource_isolated"] = True
                    metadata["execution_started"] = "unknown"
            if metadata.get("execution_kind") == "native":
                metadata["native_result"] = scrub(outcome.get("native_result") or {})
            else:
                metadata["test_report"] = scrub(build_report(metadata, outcome, events))
            db.execute("UPDATE attempts SET metadata=? WHERE attempt_id=?", (_json(metadata), attempt_id))
            self._append(db, attempt_id, "run/finished", outcome)
            db.execute("UPDATE attempts SET state=?,reason_code=?,summary=?,finished_at=?,resource_isolated=? WHERE attempt_id=?",
                       (state, str(outcome.get("reason_code") or ""), str(scrub(outcome.get("summary") or ""))[:2000],
                        time.time(), int(bool(outcome.get("resource_isolated"))), attempt_id))
            return self._publish(db, task_id, attempt_id)

    def cancel(self, task_id, attempt_id, *, expected_store_id="", timeout=10):
        with self._db(task_id, expected_store_id=expected_store_id, timeout=timeout) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            if row["state"] not in TERMINAL and not row["cancel_requested"]:
                db.execute("UPDATE attempts SET cancel_requested=1 WHERE attempt_id=?", (attempt_id,))
                self._append(db, attempt_id, "run/cancel_requested", {})
                return self._publish(db, task_id, attempt_id)
            return self._summary(db, task_id, row)

    def events(self, task_id, attempt_id, *, after_seq=0, limit=100, max_bytes=512_000, types=None, expected_store_id=""):
        limit = max(1, min(int(limit), 2000))
        max_bytes = max(4096, min(int(max_bytes), 1_000_000))
        after_seq = max(0, int(after_seq))
        event_types = ()
        if types is not None:
            if (not isinstance(types, (list, tuple)) or not types or len(types) > 20
                    or any(not isinstance(item, str) or not item or len(item) > 100 for item in types)):
                raise ValueError("record_event_types_invalid")
            event_types = tuple(dict.fromkeys(types))
        with self._db(task_id, expected_store_id=expected_store_id, query_only=True) as db:
            db.execute("BEGIN")
            row = self._row(db, attempt_id)
            page = {"items": [], "next_seq": max(after_seq, row["seq"]), "high_watermark": row["seq"],
                    "has_more": False, "sealed": row["state"] in TERMINAL, "record_source": "scout",
                    **({"types": list(event_types)} if event_types else {})}
            budget = max_bytes - _wire_size(page)
            if budget < 0:
                raise ValueError("record_event_page_budget_invalid")
            clause, type_args = "attempt_id=? AND seq>?", []
            if event_types:
                clause += " AND type IN (" + ",".join("?" for _ in event_types) + ")"
                type_args.extend(event_types)
            rows = db.execute(f"SELECT * FROM events WHERE {clause} ORDER BY seq LIMIT ?",
                              (attempt_id, after_seq, *type_args, limit))
            items, size, cursor = [], 0, after_seq
            for event in rows:
                item = {"seq": event["seq"], "ts": _timestamp(event["timestamp"]), "type": event["type"], "payload": json.loads(event["data"])}
                used = _wire_size(item)
                allowance = budget - size - (2 if items else 0)
                if used > allowance:
                    if items:
                        break
                    payload = item["payload"]
                    item["payload"] = ref = _event_ref(task_id, attempt_id, event["seq"], event["data"].encode("utf-8"))
                    if isinstance(payload, dict):
                        for key in ("capability_id", "status", "source_ref", "source_hash", "step_id", "observation_id",
                                    "assertion_id", "checker", "app", "action_seq", "effect_class"):
                            if key in payload:
                                ref[key] = payload[key]
                                if _wire_size(item) > allowance:
                                    del ref[key]
                    used = _wire_size(item)
                    if used > allowance:
                        raise ValueError("record_event_page_budget_invalid")
                items.append(item)
                size += used + (2 if len(items) > 1 else 0)
                cursor = event["seq"]
            remaining = db.execute(
                f"SELECT 1 FROM events WHERE {clause} ORDER BY seq LIMIT 1",
                (attempt_id, cursor, *type_args),
            ).fetchone()
            return {**page, "items": items, "next_seq": cursor, "has_more": remaining is not None}

    def manifest(self, task_id):
        with self._db(task_id) as db:
            attempts = [self._summary(db, task_id, row) for row in db.execute("SELECT * FROM attempts ORDER BY created_at")]
            return {"task_id": task_id, "attempts": attempts}

    def artifact(self, task_id, attempt_id, data: bytes, mime: str) -> dict:
        identifier(attempt_id)
        digest = hashlib.sha256(data).hexdigest()
        artifact_id = "a_" + hashlib.sha256((attempt_id + digest).encode()).hexdigest()
        attempt_folder = quote(attempt_id, safe="-_.")
        folder = self._folder(task_id) / "artifacts" / attempt_folder
        if not folder.resolve().is_relative_to(self._folder(task_id).resolve()):
            raise ValueError("record_path_invalid")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        filename = f"artifacts/{attempt_folder}/{artifact_id}"
        path = self._folder(task_id) / filename
        if not path.exists():
            temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            if os.name != "nt":
                fd = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        with self._db(task_id) as db:
            self._row(db, attempt_id)
            db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?)", (artifact_id, attempt_id, mime, len(data), digest, filename))
        return {"artifact_id": artifact_id, "mime": mime, "mime_type": mime, "size": len(data), "sha256": digest}

    def read_artifact(self, task_id, attempt_id, artifact_id, *, offset=0, length=262144, expected_store_id=""):
        identifier(artifact_id)
        offset, length = max(0, int(offset)), max(1, min(int(length), 524288))
        with self._db(task_id, expected_store_id=expected_store_id, query_only=True) as db:
            db.execute("BEGIN")
            self._row(db, attempt_id)
            event_ref = _EVENT_ARTIFACT.fullmatch(artifact_id)
            if event_ref:
                seq = int(event_ref[1])
                event = (db.execute("SELECT data FROM events WHERE attempt_id=? AND seq=?", (attempt_id, seq)).fetchone()
                         if seq <= 2 ** 63 - 1 else None)
                if event is None:
                    raise FileNotFoundError("artifact_missing")
                encoded = event["data"].encode("utf-8")
                ref = _event_ref(task_id, attempt_id, seq, encoded)
                if ref["artifact_id"] != artifact_id:
                    raise FileNotFoundError("artifact_missing")
                data = encoded[offset:offset + length]
                return {"artifact_id": artifact_id, "mime_type": "application/json", "total_size": len(encoded), "sha256": ref["sha256"],
                        "offset": offset, "bytes_read": len(data), "eof": offset + len(data) >= len(encoded),
                        "data_base64": base64.b64encode(data).decode("ascii")}
            row = db.execute("SELECT * FROM artifacts WHERE artifact_id=? AND attempt_id=?", (artifact_id, attempt_id)).fetchone()
            if row is None:
                raise FileNotFoundError("artifact_missing")
            path = (self._folder(task_id) / row["filename"]).resolve()
            if not path.is_relative_to(self._folder(task_id).resolve()) or path.is_symlink():
                raise ValueError("record_path_invalid")
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read(length)
            return {"artifact_id": artifact_id, "mime_type": row["mime"], "total_size": row["size"], "sha256": row["sha256"],
                    "offset": offset, "bytes_read": len(data), "eof": offset + len(data) >= row["size"],
                    "data_base64": base64.b64encode(data).decode("ascii")}

    def _record_tasks(self):
        for folder in self._folders():
            task_id = unquote(folder.name)
            if not folder.is_dir() or folder.is_symlink() or not _ID.fullmatch(task_id) or ".." in task_id:
                continue
            if not (folder / "records.sqlite3").is_file():
                continue
            yield task_id

    def _seed_pending(self):
        with self._pending_seed_lock:
            if self._pending_seeded:
                if not self._pending_seed_retry or self._pending_seed_retry[0][0] > time.monotonic():
                    return
                candidates = (self._pending_seed_retry.popleft()[1],)
            else:
                candidates = self._record_tasks()
            for task_id in candidates:
                try:
                    with self._db(task_id, query_only=True, timeout=.1) as db:
                        attempts = [row[0] for row in db.execute("SELECT attempt_id FROM outbox")]
                except (OSError, ValueError, sqlite3.Error) as exc:
                    self._pending_seed_retry.append((time.monotonic() + 60, task_id))
                    logging.getLogger(__name__).warning("Outbox seed skipped shard %r: %s", task_id, type(exc).__name__)
                    continue
                self._pending_index.seed(task_id, attempts)
            self._pending_seeded = True

    def _pending_summary(self, task_id, attempt_id, owner):
        with self._db(task_id, query_only=True, timeout=0.1) as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT o.version,o.payload,a.metadata,a.summary_version FROM outbox o "
                "LEFT JOIN attempts a ON o.attempt_id=a.attempt_id WHERE o.attempt_id=?", (attempt_id,),
            ).fetchone()
            if row is None:
                return None
            meta = json.loads(row["metadata"])
            summary = json.loads(row["payload"])
            recorded_owner = meta.get("owner_user_id", "")
            store_id = meta.get("record_store_id", "")
            if (summary.get("task_id") != task_id or summary.get("attempt_id") != attempt_id
                    or type(summary.get("summary_version")) is not int
                    or summary["summary_version"] != row["version"] or row["version"] != row["summary_version"]
                    or any(not isinstance(summary.get(key), str) for key in ("run_id", "sn", "platform", "status"))
                    or type(summary.get("sealed")) is not bool
                    or summary.get("owner_user_id", "") != recorded_owner
                    or owner is not None and owner != recorded_owner
                    or summary.get("record_store_id", "") != store_id
                    or store_id and self._store_identity(db) != store_id):
                raise ValueError("pending_summary_scope_invalid")
            return summary

    def _prune_pending(self, task_id, attempt_id, *, expected_store_id=""):
        try:
            with self._db(task_id, expected_store_id=expected_store_id, timeout=0.1) as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM outbox WHERE attempt_id=?", (attempt_id,)).fetchone() is None:
                    self._pending_index.remove(task_id, attempt_id)
        except (OSError, ValueError, sqlite3.Error):
            # A missing/locked shard or index is not evidence that the wakeup is stale.
            pass

    def handoff_blockers(self) -> tuple[int, int]:
        """Read authoritative shards; wakeup indexes and an empty worker map cannot certify a handoff."""
        pending = unfinished = 0
        terminal = sorted(TERMINAL)
        states = ",".join("?" for _ in terminal)
        for task_id, _ in handoff_folders(self.root, self.legacy_root):
            with self._db(task_id, query_only=True, timeout=.2) as db:
                outbox, active = db.execute(f"SELECT (SELECT COUNT(*) FROM ({UNCONFIRMED_RECORDS})), "
                    f"(SELECT COUNT(*) FROM attempts WHERE state NOT IN ({states}))", terminal).fetchone()
                pending += outbox
                unfinished += active
        return pending, unfinished

    def pending_page(self, limit=32, after=None, *, owner=None):
        """Page over committed wakeups; advance past inaccessible shards without dropping them."""
        self._seed_pending()
        limit = max(1, min(int(limit), 256))
        items, cursor = [], tuple(after) if after else None
        for task_id, attempt_id in self._pending_index.candidates(max(64, limit), cursor):
            cursor = (task_id, attempt_id)
            try:
                summary = self._pending_summary(task_id, attempt_id, owner)
            except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
                continue
            if summary is None:
                self._prune_pending(task_id, attempt_id)
            else:
                items.append(summary)
                if len(items) >= limit:
                    break
        return items, cursor

    def pending(self, limit=32, after=None):
        return self.pending_page(limit, after)[0]

    def acknowledge(self, task_id, attempt_id, version, *, expected_store_id=""):
        with self._db(task_id, expected_store_id=expected_store_id) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, attempt_id)
            version = int(version)
            if version < 1 or version > row["summary_version"]:
                raise ValueError("summary_ack_invalid")
            db.execute("UPDATE attempts SET acked_version=MAX(acked_version,?) WHERE attempt_id=?", (version, attempt_id))
            db.execute("DELETE FROM outbox WHERE attempt_id=? AND version<=?", (attempt_id, version))
        # A marker can only disappear after the ACK commits and a new shard write lock proves emptiness.
        self._prune_pending(task_id, attempt_id, expected_store_id=expected_store_id)

    def recover(self):
        for task_id in self._record_tasks():
            try:
                self._recover_task(task_id)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
                with self._pending_seed_lock:
                    self._pending_seed_retry.append((time.monotonic() + 60, task_id))
                logging.getLogger(__name__).warning("Record recovery skipped shard %r: %s", task_id, type(exc).__name__)
        with self._pending_seed_lock:
            self._pending_seeded = True

    def _recover_task(self, task_id):
        with self._db(task_id) as db:
            ids = [row[0] for row in db.execute("SELECT attempt_id FROM attempts WHERE state NOT IN ('pass','fail','blocked','declined','skipped','cancelled','interrupted')")]
            pending = [row[0] for row in db.execute("SELECT attempt_id FROM outbox")]
        self._pending_index.seed(task_id, pending)
        for attempt_id in ids:
            # An in-flight write cannot be proved to have stopped after a crash.
            with self._db(task_id) as db:
                calls = db.execute("SELECT type,data FROM events WHERE attempt_id=? AND type IN ('tool/call','tool/result') ORDER BY seq", (attempt_id,)).fetchall()
            active = set()
            for row in calls:
                data = json.loads(row["data"])
                key = data.get("action_seq")
                if row["type"] == "tool/call" and data.get("effect_class") == "write":
                    active.add(key)
                elif row["type"] == "tool/result":
                    active.discard(key)
            meta = self.metadata(task_id, attempt_id)
            debug = meta.get("execution_kind") == "debug"
            uncertain_scope = bool(meta.get("record_store_id"))
            if debug:
                from mino_scout.runtime import debug_commands
                command = debug_commands.current(self, task_id, attempt_id)
                if command and command["state"] in {"queued", "running"}:
                    debug_commands.finish(self, task_id, attempt_id, command["request_id"], {"status": "interrupted", "reason_code": "scout_restarted"})
                self.update_metadata(task_id, attempt_id, {"debug_state": "interrupted"})
            self.finish(task_id, attempt_id, {"status": "interrupted", "reason_code": "scout_restarted",
                "summary": "Scout 已重启，未自动重放；最后动作需核验",
                "resource_isolated": debug or uncertain_scope or bool(active),
                **({"execution_started": "unknown", "execution_stopped": False} if debug or uncertain_scope else {})})


class Recorder:
    def __init__(self, store: RecordStore, task_id: str, attempt_id: str):
        self.store, self.task_id, self.attempt_id = store, task_id, attempt_id

    def append(self, event_type, data):
        encoded = _json(data).encode()
        if len(encoded) > 262144:
            artifact = self.store.artifact(self.task_id, self.attempt_id, encoded, "application/json")
            from mino_scout.runtime.write_failure_origin import origin
            first = origin(event_type, data, 0, {})
            data = {key: data[key] for key in ("action_seq", "effect_class", "capability_id", "status", "source_ref", "source_hash", "step_id", "observation_id", "assertion_id", "checker", "app", "reason_code", "elapsed_ms") if key in data}
            if first:
                data['data'] = {'execution': {k: first[k] for k in ('execution_started', 'reason_code', 'phase')}}
                if first.get('executor_failure'):
                    data['data']['executor_failure'] = first['executor_failure']
            data.update(artifact, detail_in_artifact=True)
        return self.store.append(self.task_id, self.attempt_id, event_type, data)

    def image(self, encoded, mime):
        return self.store.artifact(self.task_id, self.attempt_id, base64.b64decode(encoded, validate=True), mime)

    def cancelled(self):
        return self.store.cancelled(self.task_id, self.attempt_id)
