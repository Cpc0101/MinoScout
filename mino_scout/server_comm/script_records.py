"""Short record RPCs and durable, independently executed script attempts.

Worker processes never listen on a socket. Control callbacks use a private pipe
to the authenticated parent's existing outbound Nexus connection.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import queue
import re
import sqlite3
import threading
import time
from dataclasses import asdict
from multiprocessing.connection import wait as wait_for_process
from pathlib import Path

from mino_scout.platform.android.device_activity import activity as android_device_activity, native_activity, native_key
from mino_scout.platform.android.ime_activity import activity as android_ime_activity
from mino_scout.platform.android.script import device_serial as android_device_serial
from mino_scout.platform.android.u2_broker import BROKER as android_u2, serve_worker as serve_android_u2
from mino_scout.runtime.records import RecordStore, Recorder, identifier, scrub
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.mail_ipc import JobMail
from mino_scout.runtime.storage_scope import manager_scope, binding
from mino_scout.tools.keep_alive.log import SLog


_WEB_LANE_WAIT_DEFAULT = 30.0


def _lane_wait_sec() -> float:
    """How long a script submission may queue for a shared Web lane."""
    raw = str(os.environ.get("MINO_WEB_LANE_WAIT_SEC", "") or "").strip()
    try:
        value = float(raw) if raw else _WEB_LANE_WAIT_DEFAULT
    except ValueError:
        value = _WEB_LANE_WAIT_DEFAULT
    return max(0.0, min(300.0, value))


def bind(core, owner: str, origin: str):
    """Called only after REGISTERED authentication, never from an RPC owner field."""
    owner = str(owner or "").strip()
    if not owner:
        raise PermissionError("record_owner_mismatch")
    from mino_scout.config import nexus_origin
    origin = nexus_origin(origin)
    from mino_scout.config import nexus_ws_url
    profile = hashlib.sha256(json.dumps([nexus_ws_url(origin), owner]).encode()).hexdigest()
    old = getattr(core, "_script_records", None)
    if old and old.profile == profile:
        return old
    if old:
        old.close()
    from mino_scout.config import config_dir
    manager = ScriptRecords(core, RecordStore(config_dir() / "accounts" / profile / "workspaces" / "execution",
        legacy_root=config_dir() / "accounts" / profile / "records"), owner, profile, origin=origin)
    core._script_records = manager
    return manager


def dispatch(core, req):
    from mino_scout.executors.base import make_event_result, now_iso
    from mino_scout.schemas import PlanEvent, EventStatus
    event = PlanEvent(seq=max(req.step_idx, 0), capability_id=req.capability_id)
    try:
        manager = getattr(core, "_script_records", None)
        if manager is None:
            raise PermissionError("record_owner_mismatch")
        data = manager.submit(req) if req.capability_id == "script.submit" else manager.read(req.capability_id, dict(req.params or {}))
        return make_event_result(event, status=EventStatus.PASS, executor_used="scout", started_at=now_iso(), elapsed_ms=0,
                                 summary=str(data.get("summary") or data.get("state") or "ok"), raw_response=data)
    except (OSError, ValueError, PermissionError, SyntaxError) as exc:
        code = str(exc)
        if isinstance(exc, FileNotFoundError):
            code = "artifact_not_found" if req.capability_id == "record.artifact" else "record_not_found"
        elif isinstance(exc, PermissionError):
            code = "record_owner_mismatch"
        elif isinstance(exc, OSError):
            code = "record_unavailable"
        return make_event_result(event, status=EventStatus.FAIL, executor_used="scout", started_at=now_iso(), elapsed_ms=0,
                                 summary=code, error=code, raw_response={"reason_code": code})


def run_legacy(core, req):
    """The synchronous compatibility entry shares the same durable worker path."""
    from dataclasses import replace
    from mino_scout.executors.base import make_event_result, now_iso
    from mino_scout.schemas import PlanEvent, EventStatus
    manager = core._script_records
    params = dict(req.params or {})
    params.setdefault("owner_user_id", manager.owner)
    params.setdefault("execution_timeout_sec", float(req.timeout_sec or 600))
    result = dispatch(core, replace(req, capability_id="script.submit", params=params))
    if result.status is not EventStatus.PASS:
        return result
    summary = result.raw_response
    deadline = time.monotonic() + float(params["execution_timeout_sec"]) + 5
    while not summary.get("sealed") and time.monotonic() < deadline:
        time.sleep(0.1)
        summary = manager.store.status(summary["task_id"], summary["attempt_id"])
    if not summary.get("sealed"):
        manager.cancel_run(req.run_id)
        summary = {**summary, "status": "blocked", "reason_code": "script_timeout", "execution_started": "unknown", "resource_isolated": True}
    status = summary["status"] if summary["status"] in {"pass", "fail", "blocked", "declined", "skipped"} else "blocked"
    return make_event_result(PlanEvent(seq=max(0, req.step_idx), capability_id="script_run"), status=EventStatus(status),
        executor_used="script", started_at=now_iso(), elapsed_ms=summary.get("elapsed_ms", 0), summary=summary.get("summary", ""),
        error=summary.get("reason_code", ""), raw_response={**summary,
            "execution": {"execution_started": summary["execution_started"], "reason_code": summary["reason_code"], "phase": summary.get("failure_stage") or "completed"},
            "script_run": {"state": summary["status"], "case_id": summary["case_id"]}})


class ScriptRecords:
    _admission_locks = tuple(threading.RLock() for _ in range(256))
    _entering_submissions = 0

    def __init__(self, core, store, owner, profile, *, origin=None):
        self.core, self.store, self.owner, self.profile = core, store, owner, profile
        from mino_scout.runtime.storage_scope import authenticated
        self.origin = origin or authenticated(owner)[0]
        self.lock = threading.RLock()
        self.jobs: dict[str, dict] = {}
        self._admitting: dict[str, tuple[str, str, threading.Event]] = {}
        self._connection_generation = ""
        self.closed = False
        self.store.recover()
        self._scratch_gc_stop = threading.Event()
        self._run_scratch_gc()
        self._scratch_gc_worker = threading.Thread(target=self._scratch_gc_loop, daemon=True,
                                                   name="scout-script-scratch-gc")
        self._scratch_gc_worker.start()
        self._postrun_stop = threading.Event()
        self._postrun_worker = threading.Thread(target=self._postrun_loop, daemon=True, name="scout-defect-outbox")
        self._postrun_worker.start()

    def _run_scratch_gc(self):
        try:
            from mino_scout.runtime.script_workspace import collect
            return collect(self.store, self.owner)
        except Exception:
            return []

    def _scratch_gc_loop(self):
        while not self._scratch_gc_stop.wait(6 * 60 * 60):
            self._run_scratch_gc()

    @manager_scope
    def _postrun_loop(self):
        from mino_scout.runtime.defect_writeback import DefectOutbox, recover_outbox
        from mino_scout.runtime.testing_settings import TestingSettings
        from mino_scout.runtime.postrun_errors import save
        while not self._postrun_stop.is_set():
            try:
                # Recover a worker crash between sealing records and enqueueing a publication.
                if TestingSettings(self.owner).get()['defect_profiles']:
                    recover_outbox(self.store, self.owner)
                    DefectOutbox(self.owner).flush(TestingSettings(self.owner).get()['defect_profiles'],
                                                 stop=self._postrun_stop.is_set, coordinate=self._coordinate_defect)
            except Exception as exc:
                save(self.owner, "daemon", "outbox", "defect_sync", type(exc).__name__)
            self._postrun_stop.wait(20)

    def _coordinate_defect(self, job, value, profile, *, op, issue):
        from mino_scout.runtime.defect_writeback import PublicationError, creation_destination
        from mino_scout.server_comm.nexus_link import validate_reply
        if getattr(self, 'closed', False) or getattr(self.core, '_control_origin', self.origin) != self.origin:
            raise PublicationError('defect_coordination_origin_changed', retry_after=20)
        call = getattr(self.core, 'nexus_call', None)
        if not callable(call):
            raise PublicationError('defect_coordination_unavailable', retry_after=20)
        req = P.Execute(run_id=value['task_id'], step_idx=-1, sn='', capability_id='defect.coordinate', params={
            'session_id': value['source_record']['session_id'], 'job_id': job['id'], 'fingerprint': value['fingerprint'],
            'destination_hash': creation_destination(profile), 'op': op, 'issue': issue}, timeout_sec=15)
        try:
            reply = validate_reply(req, call(req, 15))
            data = reply.data
            import re
            if (getattr(reply.status, 'value', reply.status) != 'pass' or data.get('contract') != 'defect_creation.v1'
                    or type(data.get('can_create')) is not bool or data.get('state') not in {'claimed', 'published'}
                    or not re.fullmatch('[0-9a-f]{64}', str(data.get('claim_id', '')))
                    or not isinstance(data.get('issue'), str) or len(data['issue']) > 200
                    or data['issue'] and not re.fullmatch('[A-Za-z0-9_-]+', data['issue'])
                    or (data['state'] == 'published') != bool(data['issue'])
                    or data['issue'] and data['can_create']):
                raise ValueError('defect_coordination_invalid')
            return data
        except Exception:
            # No claim acknowledgement means no permission to create an external issue.
            raise PublicationError('defect_coordination_unavailable', retry_after=20) from None

    def _owner(self, supplied):
        if str(supplied or "") != self.owner:
            raise PermissionError("record_owner_mismatch")

    def _resolve(self, params):
        self._owner(params.get("owner_user_id"))
        task_id = identifier(params.get("task_id"))
        attempt_id = str(params.get("attempt_id") or "")
        session_id = str(params.get("session_id") or "")
        if not attempt_id:
            matches = [row for row in self.store.manifest(task_id)["attempts"] if row["session_id"] == session_id]
            if len(matches) != 1:
                raise FileNotFoundError("record_not_found")
            attempt_id = matches[0]["attempt_id"]
        row = self.store.status(task_id, identifier(attempt_id), expected_store_id=self._store_id(params))
        if row["owner_user_id"] != self.owner or (session_id and session_id != row["session_id"]):
            raise PermissionError("record_owner_mismatch")
        return task_id, attempt_id

    @manager_scope
    def read(self, capability, params):
        self._owner(params.get("owner_user_id"))
        store_id = self._store_id(params)
        if capability == "record.admission_scope":
            scope = {key: identifier(params.get(key)) for key in ("task_id", "session_id", "attempt_id")}
            return {**scope, "owner_user_id": self.owner,
                    P.SCRIPT_STORE_KEY: self.store.admission_store_id(scope["task_id"])}
        if capability == "record.cancel" and params.get(P.SCRIPT_ADMISSION_KEY) is True:
            with self._admission_locks[hash(params.get("attempt_id")) % len(self._admission_locks)]:
                if self.store.preaccept_cancel(identifier(params.get("task_id")), identifier(params.get("attempt_id")),
                                               identifier(params.get("session_id")), self.owner, expected_store_id=store_id):
                    return P.script_admission_receipt("cancelled_before_accept", "task_cancelled", params)
        if capability in {"testing.settings", "testing.configure"}:
            from mino_scout.runtime.testing_settings import TestingSettings
            settings = TestingSettings(self.owner)
            return settings.update(params.get("settings")) if capability == "testing.configure" else settings.public()
        if capability == "debug.capabilities":
            return {"debug_api_version": 1, "checkpoint_api_version": 1, "formal_origin_verification": True}
        if capability == "debug.prepare":
            return self.prepare_debug(params)
        if capability == "record.manifest":
            result = self.store.manifest(identifier(params.get("task_id")))
            if any(row["owner_user_id"] != self.owner for row in result["attempts"]):
                raise PermissionError("record_owner_mismatch")
            return result
        try:
            task_id, attempt_id = self._resolve(params)
        except FileNotFoundError:
            if capability != "record.status" or not store_id:
                raise
            for key in ("task_id", "session_id", "attempt_id"):
                identifier(params.get(key))
            return P.script_admission_receipt("not_accepted", "record_not_found", params)
        if capability == "defect.status":
            from mino_scout.runtime.defect_writeback import DefectOutbox
            from mino_scout.runtime.testing_settings import TestingSettings
            return {"task_id": task_id, "items": DefectOutbox(self.owner).list(
                task_id, profiles=TestingSettings(self.owner).get()['defect_profiles']), "location": "scout_library"}
        if capability == "defect.sync":
            from mino_scout.runtime.defect_writeback import sync
            return sync(self.store, self.owner, task_id, coordinate=self._coordinate_defect)
        if capability.startswith("report."):
            from mino_scout.runtime.allure_reports import AllureReports
            reports = AllureReports(self.owner)
            if capability == "report.source":
                return reports.source(self.store, task_id, attempt_id)
            report_id = str(params.get("report_id") or "")
            if capability == "report.file":
                return reports.read(report_id, params.get("filename"), params.get("offset", 0), params.get("length", 262144))
            if capability == "report.stage":
                return reports.stage(report_id, params.get("source_id"), **{key: params.get(key) for key in
                    ("offset", "data_base64", "sha256", "size_bytes")})
            if capability == "report.build":
                return reports.build(report_id, task_id=task_id, expected=params.get("expected"), sources=params.get("sources"))
            raise ValueError("report_operation_unknown")
        if capability.startswith("debug."):
            from mino_scout.runtime import debug_commands
            if self.store.metadata(task_id, attempt_id).get("execution_kind") != "debug":
                raise ValueError("debug_session_required")
            if capability == "debug.wait":
                return self.store.wait(task_id, attempt_id, after_version=params.get("after_version", 0),
                    timeout_sec=params.get("wait_timeout_sec", 20), request_id=params.get("client_request_id", ""),
                    terminal_only=params.get("terminal_only", False))
            if capability == "debug.status":
                from mino_scout.runtime.debug_checkpoints import progress
                return {**debug_commands.status(self.store, task_id, attempt_id, params.get("client_request_id", "")),
                        "authoring_progress": progress(self.store, task_id, attempt_id)}
            if capability == "debug.checkpoint_get":
                from mino_scout.runtime.debug_checkpoints import get
                return get(self.store, task_id, attempt_id, params.get("checkpoint_id", ""))
            if capability == "debug.cancel":
                return debug_commands.cancel(self.store, task_id, attempt_id, params.get("client_request_id"))
            if capability in {"debug.execute", "debug.reset", "debug.checkpoint"}:
                with self.lock:
                    return debug_commands.submit(self.store, task_id, attempt_id,
                        {**params, "kind": capability.split(".")[1]},
                        accept_new=self.jobs.get(attempt_id, {}).get("task_id") == task_id and not self.closed)
            if capability == "debug.close":
                return self.read("record.cancel", params)
            raise ValueError("debug_operation_unknown")
        if capability == "record.wait":
            return self.store.wait(task_id, attempt_id, after_version=params.get("after_version", 0),
                                   timeout_sec=params.get("wait_timeout_sec", 20))
        if capability == "record.status":
            return self.store.status(task_id, attempt_id, expected_store_id=store_id)
        if capability == "record.resource_status":
            return self.resource_status(task_id, attempt_id, expected_store_id=store_id)
        if capability == "record.network":
            from mino_scout.runtime.network_records import query
            return query(self.store, task_id, attempt_id, **{key: params[key] for key in
                ("after_seq", "limit", "method", "url_contains", "status_code", "phase") if key in params})
        if capability == "record.events":
            return self.store.events(task_id, attempt_id, after_seq=params.get("after_seq", 0), limit=params.get("limit", 100),
                                     max_bytes=params.get("max_bytes", 524288), types=params.get("types"), expected_store_id=store_id)
        if capability == "record.artifact":
            return self.store.read_artifact(task_id, attempt_id, params.get("artifact_id"), offset=params.get("offset", 0),
                                            length=params.get("length", 262144), expected_store_id=store_id)
        if capability == "record.cancel":
            result = self.store.cancel(task_id, attempt_id, expected_store_id=store_id)
            with self.lock:
                self._signal_cancel(task_id, attempt_id)
            return result
        raise ValueError("record_operation_unknown")

    @staticmethod
    def _store_id(fields):
        value = fields.get(P.SCRIPT_STORE_KEY)
        if P.SCRIPT_STORE_KEY in fields and not P.valid_record_store_id(value):
            raise ValueError("record_store_identity_invalid")
        return value or ""

    def prepare_debug(self, params):
        from mino_scout.runtime.workspaces import authoring_workspace, source_snapshot
        from mino_scout.runtime.script_config import _Config, _load_apps
        root = authoring_workspace(params.get("workspace", ""), self.store.root)
        apps, problem = _load_apps(root)
        key = str(params.get("app_key") or "")
        if problem or not apps or key not in apps:
            raise ValueError("debug_app_key_missing")
        config = _Config(apps, str(params.get("env_profile") or ""), problem)
        if getattr(config, key).platform != params.get("platform"):
            raise ValueError("platform_mismatch")
        _, hashes, digest = source_snapshot(root)
        return {"debug_api_version": 1, "workspace": str(root), "workspace_hash": digest, "file_count": len(hashes), "node_id": self.core.node_id}

    def resource_status(self, task_id, attempt_id, *, expected_store_id=""):
        """Fresh stop proof for an explicit Web isolation review, never a verdict rewrite."""
        from mino_scout.runtime.process_retirement import foreign_runtime_processes, process_started_at
        from mino_scout.service import run_lock_held
        summary = self.store.status(task_id, attempt_id, expected_store_id=expected_store_id)
        meta = self.store.metadata(task_id, attempt_id, expected_store_id=expected_store_id)
        generation = self.core.binding_guard.process_generation
        original_generation = str(meta.get("scout_process_generation") or "")
        started = process_started_at()
        finished = meta.get("finished_at")
        if not finished and summary.get("finished_at"):
            from datetime import datetime
            finished = datetime.fromisoformat(summary["finished_at"]).timestamp()
        lock_held = run_lock_held()
        same_process = (original_generation == generation
                        and summary.get("execution_stopped") is True
                        and summary.get("browser_closed") is True
                        and not meta.get("worker_process_stop"))
        needs_legacy_scan = (not same_process and not original_generation
                             and type(finished) in (int, float)
                             and started > finished + 120 and lock_held)
        foreign_count = foreign_runtime_processes(summary["sn"]) if needs_legacy_scan else 0
        with self.lock:
            active = self.jobs.get(attempt_id, {}).get("task_id") == task_id
            lane_active = self.core._web_v5.lane_index(attempt_id) is not None
            generation_retired = (not same_process and bool(original_generation)
                                  and original_generation != generation and lock_held
                                  and not active and not lane_active)
            legacy_retired = (needs_legacy_scan and not active and not lane_active and foreign_count == 0)
            retired = generation_retired or legacy_retired
            from mino_scout.runtime.worker_stop import stopped as tree_stopped
            tree_proof = meta.get("worker_process_stop")
            terminated = (original_generation == generation and not active
                          and tree_stopped(tree_proof))
            confirmed = (summary["platform"] == "web" and summary["sealed"]
                         and not active and (same_process or retired or terminated))
            if confirmed and lane_active:
                confirmed = self.core._web_v5.release_stopped_external(
                    attempt_id, run_id=summary["run_id"], kind="script")
            return {**summary, "resource_stop": {
                "contract": "script_resource_stop.v1", "stop_confirmed": bool(confirmed),
                "worker_active": active, "browser_closed": bool(confirmed),
                "mode": "terminated_attempt" if terminated else "same_process" if same_process else "retired_generation" if retired else "unconfirmed",
                **({"process_tree_stop": tree_proof} if terminated else {}),
                "scout_process_generation": generation, "process_started_at": started,
                "reason_code": "web_lane_stopped" if confirmed else "stop_evidence_required",
            }}

    def _claim_web_lane(self, payload, timeout, cancel_event):
        """Wait for a lane outside ``self.lock``; callers keep admission brief."""
        lane_key = payload.attempt_id or payload.session_id
        wait = _lane_wait_sec()
        deadline = time.monotonic() + min(wait, float(timeout)) if wait > 0 else None
        claim_state = self.core._web_v5.claim_external_state(
            lane_key, run_id=payload.run_id, kind="script", deadline=deadline, cancel_event=cancel_event
        )
        if claim_state == "cancelled":
            current = self.store.status(payload.task_id, payload.attempt_id)
            cancelled = current["cancel_requested"] or self.closed
            return claim_state, None, self.store.finish(payload.task_id, payload.attempt_id, {
                "status": "cancelled" if cancelled else "blocked",
                "reason_code": "cancelled" if cancelled else "worker_interrupted",
                "summary": "Web lane 等待已停止", "execution_started": "no", "failure_stage": "admission",
            })
        if claim_state == "quarantined":
            summary = self.store.finish(payload.task_id, payload.attempt_id, {
                "status": "blocked", "reason_code": "lane_quarantined",
                "summary": "Web lane 已隔离", "execution_started": "no",
                "failure_stage": "admission", "resource_isolated": True,
            })
            return claim_state, None, summary
        if claim_state not in {"created", "reused"}:
            summary = self.store.finish(payload.task_id, payload.attempt_id, {
                "status": "blocked", "reason_code": "resource_busy",
                "summary": f"Web lane 已满（已等待 {wait:g}s）", "execution_started": "no",
                "failure_stage": "admission", "resource_isolated": False,
            })
            return claim_state, None, summary
        lane_index = self.core._web_v5.lane_index(lane_key)
        if lane_index is None:
            if claim_state == "created":
                self.core._web_v5.release_external(lane_key)
            summary = self.store.finish(payload.task_id, payload.attempt_id, {
                "status": "blocked", "reason_code": "lane_index_unavailable",
                "summary": "Web lane 索引不可用", "execution_started": "no",
                "failure_stage": "admission", "resource_isolated": False,
            })
            return claim_state, None, summary
        return claim_state, lane_index, None

    @manager_scope
    def submit(self, req):
        from mino_scout.server_comm.script_dispatch import _payload
        payload = _payload(req)
        self._owner(payload.owner_user_id)
        if payload.platform == "api":
            from mino_scout.executors.api_executor import ApiExecutor
            if payload.sn != f"api{self.core.node_id}":
                raise ValueError("api_identity_conflict")
            executor = self.core.executors.get("api")
            if not isinstance(executor, ApiExecutor) or not executor.probe()[0]:
                raise ValueError("api_runtime_unavailable")
        payload.task_id = identifier(payload.task_id or payload.run_id)
        payload.attempt_id = identifier(payload.attempt_id or payload.session_id)
        identifier(payload.session_id)
        timeout = float(payload.execution_timeout_sec)
        if not 1 <= timeout <= 86400:
            raise ValueError("execution_timeout_invalid")
        immutable = {"script": asdict(payload), "device_hint": dict(req.device_hint or {})}
        store_id = self._store_id(immutable["device_hint"])
        digest = hashlib.sha256(json.dumps(immutable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        metadata = {**asdict(payload), "node_id": self.core.node_id,
                    "environment": dict(req.device_hint or {}), "execution_started": "no",
                    "scout_process_generation": self.core.binding_guard.process_generation,
                    **({"run_purpose": "authoring"} if payload.execution_kind == "debug" else {})}
        if store_id:
            metadata[P.SCRIPT_STORE_KEY] = store_id
        serial = android_device_serial(payload.sn, req.device_hint or {}).strip() if payload.platform == "android" else ""
        with self.lock:
            self._entering_submissions += 1
        try:
            with android_ime_activity.use(serial) as admitted:
                return self._admit(req, payload, timeout, metadata, digest, store_id, serial, admitted)
        finally:
            with self.lock:
                self._entering_submissions -= 1

    def _admit(self, req, payload, timeout, metadata, digest, store_id, android_serial, ime_admitted):
        with self._admission_locks[hash(payload.attempt_id) % len(self._admission_locks)]:
            if self.closed:
                raise ValueError("record_unavailable")
            existing = self.store.existing(payload.task_id, payload.attempt_id, digest, expected_store_id=store_id)
            if existing is not None:
                return existing
            from mino_scout.runtime.slot import is_draining
            if is_draining():
                raise ValueError("node_draining")
            asleep = getattr(self.core, "_asleep", False)
            if (not asleep and payload.platform == "web" and payload.execution_kind in {"case", "native"}
                    and (req.device_hint or {}).get(P.SCRIPT_ADMISSION_KEY) is True):
                return self._submit_deferred_web(req, payload, timeout, metadata, digest, store_id)
            if payload.execution_kind == "debug" and ime_admitted:
                self.prepare_debug({"workspace": payload.workspace, "app_key": (req.device_hint or {}).get("app_key"), "platform": payload.platform, "env_profile": (req.device_hint or {}).get("env", "")})
            summary, created = self.store.create(payload.task_id, payload.attempt_id, metadata, digest, expected_store_id=store_id)
            if not created:
                return summary
            with self.lock:
                pending = self._admitting.get(payload.attempt_id)
                active_owner = self.jobs.get(payload.attempt_id, {}).get("task_id") or (pending[0] if pending else None)
                conflicts = any(job["sn"] == payload.sn for job in self.jobs.values())
            if active_owner and active_owner != payload.task_id:
                return self.store.finish(payload.task_id, payload.attempt_id, {"status": "blocked",
                    "reason_code": "attempt_identity_conflict", "summary": "执行标识已被其他任务占用",
                    "execution_started": "no", "failure_stage": "admission"})
            if asleep:
                return self.store.finish(payload.task_id, payload.attempt_id, {"status": "blocked", "reason_code": "scout_asleep",
                    "summary": "节点正在休眠", "execution_started": "no", "failure_stage": "admission"})
            if not ime_admitted or getattr(self.core, "_update_busy", False) or (payload.platform != "web" and conflicts):
                return self.store.finish(payload.task_id, payload.attempt_id, {"status": "blocked", "reason_code": "resource_busy",
                    "summary": "Android 输入法维护进行中" if not ime_admitted else "目标设备已有执行或节点正在更新",
                    "execution_started": "no", "failure_stage": "admission"})

            admission = (payload.task_id, payload.run_id, threading.Event())
            with self.lock:
                self._admitting[payload.attempt_id] = admission
        try:
            return self._launch_admitted(req, payload, timeout, summary,
                                         cancel_event=admission[2], android_serial=android_serial)
        finally:
            with self.lock:
                if self._admitting.get(payload.attempt_id) is admission:
                    self._admitting.pop(payload.attempt_id, None)

    def _submit_deferred_web(self, req, payload, timeout, metadata, digest, store_id):
        # Caller holds only the attempt stripe across the nonblocking claim and durable admission.
        task_id, attempt_id = payload.task_id, payload.attempt_id
        if self.store.preaccept_cancelled(task_id, attempt_id, payload.session_id, self.owner, expected_store_id=store_id):
            return P.script_admission_receipt("cancelled_before_accept", "task_cancelled", metadata)
        with self.lock:
            if attempt_id in self.jobs or attempt_id in self._admitting:
                raise ValueError("attempt_identity_conflict")
        if getattr(self.core, "_update_busy", False):
            return P.script_admission_receipt("deferred", "scout_updating", metadata)
        pool = self.core._web_v5
        state = pool.claim_external_state(attempt_id, run_id=payload.run_id, kind="script")
        if state == "busy":
            return P.script_admission_receipt("deferred", "scout_web_capacity", metadata)
        if state != "created":
            raise ValueError("lane_quarantined" if state == "quarantined" else "attempt_identity_conflict")
        try:
            index = pool.lane_index(attempt_id)
            if index is None:
                raise ValueError("lane_index_unavailable")
            summary, created = self.store.create(task_id, attempt_id, metadata, digest, expected_store_id=store_id)
            if created:
                return self._launch_admitted(req, payload, timeout, summary, lane=(attempt_id, index, state))
            pool.release_external(attempt_id)
            return summary
        except Exception:
            # Never free an owned lane once a child may have started.
            with self.lock:
                still_unstarted = attempt_id not in self.jobs
            if still_unstarted:
                pool.release_external(attempt_id)
            raise

    def _launch_admitted(self, req, payload, timeout, summary, *, lane=None, cancel_event=None, android_serial=""):
        lane_key = ""
        lane_index = None
        claim_state = ""
        if lane is not None:
            lane_key, lane_index, claim_state = lane
        elif payload.platform == "web":
            lane_key = payload.attempt_id or payload.session_id
            claim_state, lane_index, refused = self._claim_web_lane(payload, timeout, cancel_event)
            if refused is not None:
                return refused
        current = self.store.status(payload.task_id, payload.attempt_id)
        with self.lock:
            active = self.jobs.get(payload.attempt_id)
            reason = ("cancelled" if current.get("cancel_requested") or (self.closed and cancel_event is not None) else
                      "record_unavailable" if self.closed else
                      "scout_asleep" if getattr(self.core, "_asleep", False) else
                      "attempt_identity_conflict" if active else
                      "resource_busy" if getattr(self.core, "_update_busy", False)
                      or (payload.platform != "web" and any(job["sn"] == payload.sn for job in self.jobs.values())) else "")
        if reason or current.get("sealed"):
            if lane_key and claim_state == "created":
                self.core._web_v5.release_external(lane_key)
            if current.get("sealed"):
                return current
            if reason == "cancelled" and not current.get("cancel_requested"):
                try:
                    self.store.cancel(payload.task_id, payload.attempt_id, timeout=.1)
                except (OSError, sqlite3.Error, ValueError, RuntimeError):
                    pass  # The no-start terminal cancellation below is still authoritative.
            return self.store.finish(payload.task_id, payload.attempt_id, {
                "status": "cancelled" if reason == "cancelled" else "blocked", "reason_code": reason,
                "summary": "执行前准入已失效", "execution_started": "no", "failure_stage": "admission"})
        process = parent_pipe = child_pipe = u2_parent = u2_child = mail_parent = mail_child = job = None
        device_claim = None
        if payload.platform in {"android", "mac", "win", "ios"}:
            registry = android_device_activity if payload.platform == "android" else native_activity
            key_sn = android_serial if payload.platform == "android" else native_key(payload.platform, payload.sn, req.device_hint)
            device_claim = registry.claim(key_sn)
            if device_claim is None:
                return self.store.finish(payload.task_id, payload.attempt_id, {"status": "blocked",
                    "reason_code": "resource_busy", "summary": "设备正在使用或已隔离",
                    "execution_started": "no", "failure_stage": "admission"})
        try:
            ctx = multiprocessing.get_context("spawn")
            stop = ctx.Event()
            connected = ctx.Event()
            connection_changed = ctx.Event()
            connection_interrupted = ctx.Event()
            launch = ctx.Event()
            parent_pipe, child_pipe = ctx.Pipe()
            worker_args = (str(self.store.root), asdict(payload), asdict(req), child_pipe, stop, connected,
                           connection_changed, connection_interrupted, launch, self.origin)
            u2_parent, u2_child = ctx.Pipe()
            mail_parent, mail_child = ctx.Pipe()
            desktop_identity = None
            if payload.platform in {"mac", "win"}:
                from mino_scout.executors.desktop import get_desktop_runtime
                desktop_identity = get_desktop_runtime().worker_identity()
            worker_args += (str(self.store.legacy_root) if self.store.legacy_root is not None else None, (u2_child, mail_child))
            if desktop_identity is not None:
                worker_args += (desktop_identity,)
            process = ctx.Process(target=_worker, args=worker_args, daemon=True,
                                  name="scout-script-" + payload.attempt_id[:16])
            job = {"task_id": payload.task_id, "attempt_id": payload.attempt_id, "run_id": payload.run_id,
                   "session_id": payload.session_id, "case_id": payload.case_id,
                   "sn": payload.sn, "platform": payload.platform, "execution_kind": payload.execution_kind,
                   "stop": stop, "connected": connected, "connection_changed": connection_changed,
                   "connection_interrupted": connection_interrupted,
                   "launch": launch, "process": process, "lane_key": lane_key,
                   "lane_index": lane_index, "claim_state": claim_state, "android_serial": android_serial,
                   "android_claim": device_claim}
            # Process.start drops its args; named semaphores must survive child unpickling.
            job["launch_done"] = threading.Event()
            with self.lock:
                if (self.closed or (payload.platform != "web" and
                                    any(j["sn"] == payload.sn for j in self.jobs.values()))):
                    raise RuntimeError("worker_admission_changed")
                (connected if self._connection_generation else connection_changed).set()
                self.jobs[payload.attempt_id] = job
            process.start()
            child_pipe.close()
            if u2_child is not None:
                u2_child.close()
                mail_child.close()
            from mino_scout.runtime.worker_stop import WorkerTree
            job["tree"] = WorkerTree(process.pid, contain=True)
            if os.name == "nt" and job["tree"].job is None:
                raise RuntimeError("worker_containment_unavailable")
            if u2_parent is not None:
                broker_closed = job["u2_closed"] = threading.Event()
                debug_cancel = job["u2_debug_cancel"] = threading.Event()
                process_exit = process.sentinel
                life_deadline = (float("inf") if payload.execution_kind == "debug" else time.monotonic() + timeout)

                def broker_stopped():
                    return (self.closed or broker_closed.is_set() or stop.is_set()
                            or time.monotonic() >= life_deadline or bool(wait_for_process([process_exit], timeout=0)))

                def allow_mail():
                    return (not broker_stopped() and connected.is_set() and not connection_changed.is_set()
                            and not debug_cancel.is_set())
                mail = job["mail"] = JobMail(self.core, owner=self.owner, origin=self.origin,
                                             run_id=payload.run_id, task_id=payload.task_id,
                                             attempt_id=payload.attempt_id, live=allow_mail)

                threading.Thread(
                    target=serve_android_u2, kwargs=dict(pipe=u2_parent, serial=android_serial,
                        run_id=payload.run_id, attempt_id=payload.attempt_id, stopped=broker_stopped,
                        write_allowed=lambda: connected.is_set() and not connection_changed.is_set()
                        and not debug_cancel.is_set()), daemon=True, name="scout-script-u2-rpc",
                ).start()
                threading.Thread(
                    target=serve_android_u2, kwargs=dict(pipe=mail_parent, serial=android_serial,
                        run_id=payload.run_id, attempt_id=payload.attempt_id, stopped=broker_stopped,
                        write_allowed=lambda: False, mail=mail, mail_only=True), daemon=True, name="scout-script-mail-rpc",
                ).start()
            if self.closed or (cancel_event is not None and cancel_event.is_set()) or self.store.cancelled(payload.task_id, payload.attempt_id):
                stop.set()
            launch.set()
            worker = threading.Thread(target=self._monitor, args=(job, parent_pipe, timeout), daemon=True, name="scout-script-monitor")
            job["monitor"] = worker
            worker.start()
        except Exception as exc:
            with self.lock:
                if self.jobs.get(payload.attempt_id) is job:
                    self.jobs.pop(payload.attempt_id, None)
            if job is not None and "u2_closed" in job:
                job["u2_closed"].set()
                if job.get("mail") is not None:
                    job["mail"].close()
            for endpoint in (parent_pipe, child_pipe, u2_parent, u2_child, mail_parent, mail_child):
                if endpoint is not None:
                    endpoint.close()
            started = process is not None and process.pid is not None
            stopped_proof = None
            try:
                if started:
                    stopped_proof = _terminate(process)
            finally:
                if device_claim is not None:
                    device_claim.settle(
                        isolated=started,
                        stopped=not started or bool(isinstance(stopped_proof, dict) and stopped_proof.get("process_tree_stopped") is True),
                    )
            if lane_key and claim_state == "created":
                if started:
                    self.core._web_v5.quarantine_external(lane_key)
                else:
                    self.core._web_v5.release_external(lane_key)
            return self.store.finish(payload.task_id, payload.attempt_id, {"status": "fail", "reason_code": "worker_start_failed",
                "summary": type(exc).__name__, "execution_started": "no", "failure_stage": "admission",
                "resource_isolated": bool(started)})
        finally:
            if job is not None and "launch_done" in job:
                job["launch_done"].set()
        return summary

    def _revalidate(self, job, timeout):
        """Renew only this attempt on the currently authenticated connection."""
        from mino_scout.server_comm.nexus_link import NexusCallbackError, validate_reply

        def current(generation):
            return (bool(generation) and generation == self._connection_generation
                    and generation == self.core.binding_guard.connection_generation
                    and not self.closed and self.jobs.get(job["attempt_id"]) is job
                    and job["connected"].is_set() and not job["stop"].is_set())

        with self.lock:
            generation = self._connection_generation
            if not current(generation):
                raise NexusCallbackError("nexus_disconnected")
            scope = {
                "task_id": job["task_id"], "session_id": job["session_id"], "attempt_id": job["attempt_id"],
                "case_id": job["case_id"], "owner_user_id": self.owner, "node_id": self.core.node_id,
                "node_connection_generation": generation,
            }
        request = P.Execute(run_id=job["task_id"], step_idx=-1, sn=job["sn"], platform=job["platform"],
                            capability_id="script.lease", params={"op": "revalidate", **scope}, timeout_sec=timeout)
        ask = getattr(self.core, "nexus_call", None)
        if not callable(ask):
            raise NexusCallbackError("nexus_unreachable")
        reply = validate_reply(request, ask(request, timeout))
        data = dict(reply.data or {})
        epoch = data.pop("resource_epoch_digest", None)
        expected = {"contract": "script.lease.revalidation.v1", **scope, "sn": job["sn"], "occupied": True}
        with self.lock:
            if not current(generation):
                raise NexusCallbackError("nexus_disconnected")
            if (getattr(reply.status, "value", reply.status) != "pass" or data != expected
                    or data.get("occupied") is not True or not isinstance(epoch, str)
                    or re.fullmatch(r"[0-9a-f]{64}", epoch) is None):
                raise NexusCallbackError("nexus_revalidation_rejected")
            job["connection_changed"].clear()
        return reply

    @manager_scope
    def _monitor(self, job, pipe, timeout):
        process = job["process"]
        debugging = job.get("execution_kind") == "debug"
        deadline = float("inf") if debugging else time.monotonic() + timeout
        fragment_stopping = None
        stop_reason = ""
        stopping = None
        outcome = None
        from mino_scout.runtime.worker_stop import WorkerTree, stopped as tree_stopped
        tree = job.get("tree") or WorkerTree(process.pid, contain=True)
        stop_proof = None
        terminal_recorded = False
        next_capture_at = 0.0
        replies = queue.SimpleQueue()
        callback_thread = None

        def callback(message):
            ask = getattr(self.core, "nexus_call", None)
            try:
                req = P.Execute(**message["request"])
                if req.capability_id == "script.lease" and req.params.get("op") == "revalidate":
                    reply = self._revalidate(job, message["timeout"])
                else:
                    reply = ask(req, message["timeout"]) if callable(ask) else None
                if job.get("mail") is not None and reply is not None:
                    job["mail"].note_account(req, reply)
                result = {"reply": asdict(reply) if reply is not None else None}
            except Exception as exc:
                from mino_scout.server_comm.nexus_link import NexusCallbackError
                result = {"reply": None, "callback_error": exc.code if isinstance(exc, NexusCallbackError) else "nexus_transport_error"}
            replies.put({**result, "callback_request_id": message.get("callback_request_id")})

        try:
            while process.is_alive():
                # Process discovery has a separate cadence from the 100ms
                # cancellation/IPC checks. terminate() always captures afresh.
                if time.monotonic() >= next_capture_at:
                    tree.capture()
                    next_capture_at = time.monotonic() + 0.5
                try:
                    readable = pipe.poll(0.1)
                except (EOFError, OSError):
                    break
                if readable:
                    try:
                        message = pipe.recv()
                    except (EOFError, OSError):
                        break
                    if message.get("kind") == "result":
                        outcome = message["outcome"]
                    elif message.get("kind") == "call":
                        if callback_thread is not None and callback_thread.is_alive():
                            replies.put({"reply": None, "callback_error": "nexus_callback_busy",
                                         "callback_request_id": message.get("callback_request_id")})
                        else:
                            callback_thread = threading.Thread(target=callback, args=(message,), daemon=True,
                                                               name="scout-script-callback")
                            callback_thread.start()
                while not replies.empty():
                    try:
                        pipe.send(replies.get_nowait())
                    except (BrokenPipeError, OSError):
                        break
                if debugging:
                    from mino_scout.runtime import debug_commands
                    command = debug_commands.current(self.store, job["task_id"], job["attempt_id"])
                    overdue = command and command["state"] == "running" and time.time() >= command["started_at"] + command["timeout_sec"]
                    cancelled = command and command["state"] == "running" and command["cancel_requested"]
                    if (u2_debug_cancel := job.get("u2_debug_cancel")) is not None:
                        if overdue or cancelled:
                            u2_debug_cancel.set()
                        else:
                            u2_debug_cancel.clear()
                    if overdue or cancelled:
                        stop_reason = "cancelled" if cancelled else "script_timeout"
                        fragment_stopping = fragment_stopping or time.monotonic()
                        if time.monotonic() - fragment_stopping >= 2:
                            stop_proof = tree.terminate(process)
                            break
                    else:
                        fragment_stopping = None
                        stop_reason = ""
                if job["stop"].is_set() or time.monotonic() >= deadline:
                    job["stop"].set()
                    stopping = stopping or time.monotonic()
                    if time.monotonic() - stopping >= 2:
                        stop_proof = tree.terminate(process)
                        break
            process.join(timeout=2)
            if process.is_alive():
                stop_proof = tree.terminate(process)
            if process.is_alive():
                raise RuntimeError("worker_stop_unconfirmed")
            if outcome is None:
                try:
                    message = pipe.recv() if pipe.poll() else {}
                except (EOFError, OSError):
                    message = {}
                if message.get("kind") == "result":
                    outcome = message["outcome"]
            if stop_proof is None:
                stop_proof = tree.terminate(process)
            current = self.store.status(job["task_id"], job["attempt_id"])
            closed_at = job.get("scout_close_at")
            closed_before_deadline = closed_at is not None and closed_at <= deadline
            if outcome is None:
                timed_out = stop_reason == "script_timeout" or (time.monotonic() >= deadline and not closed_before_deadline)
                outcome = {"status": "blocked", "reason_code": "script_timeout" if timed_out else "worker_interrupted",
                           "summary": "执行进程已停止，最后动作需要核验", "execution_started": "unknown",
                           "resource_isolated": True, "failure_stage": "execution"}
                if (stop_reason == "cancelled" or current.get("cancel_requested") or closed_before_deadline) and not timed_out:
                    outcome.update(status="cancelled", reason_code="cancelled")
            elif (closed_before_deadline and stop_reason != "script_timeout"
                  and outcome.get("reason_code") in {"script_timeout", "worker_interrupted"}):
                # Preserve the worker's proof; a local shutdown request is not a timer.
                outcome.update(status="cancelled", reason_code="cancelled")
            # store.start is the first durable operation before any execution or callback.
            if current.get("started_at") is None and outcome.get("reason_code") in {
                    "worker_interrupted", "cancelled", "script_timeout"}:
                cancelled = bool(current.get("cancel_requested") or closed_before_deadline)
                outcome = {"status": "cancelled" if cancelled else "fail",
                           "reason_code": "cancelled" if cancelled else "worker_start_failed",
                           "summary": f"Worker exited before startup (exitcode={process.exitcode})",
                           "execution_started": "no", "resource_isolated": False,
                           "failure_stage": "admission"}
            if debugging:
                from mino_scout.runtime import debug_commands
                command = debug_commands.current(self.store, job["task_id"], job["attempt_id"])
                if command and command["state"] in {"queued", "running"}:
                    receipt = debug_commands.finish(self.store, job["task_id"], job["attempt_id"], command["request_id"],
                        {"status": "cancelled" if command["cancel_requested"] or outcome["reason_code"] == "cancelled" else
                            "failed" if outcome["reason_code"] == "script_timeout" else "interrupted",
                         "reason_code": "cancelled" if command["cancel_requested"] else outcome["reason_code"],
                         "execution_started": "no" if command["state"] == "queued" else "unknown",
                         "write_stopped": command["state"] != "queued"})
                    self.store.update_metadata(job["task_id"], job["attempt_id"], {"debug_last_command": receipt})
                self.store.update_metadata(job["task_id"], job["attempt_id"], {"debug_state": "closed"})
            if stop_proof is not None:
                self.store.update_metadata(job["task_id"], job["attempt_id"], {"worker_process_stop": stop_proof})
            tree_confirmed = tree_stopped(stop_proof)
            if not tree_confirmed:
                outcome["resource_isolated"] = True
                if job.get("execution_kind") == "native":
                    outcome["browser_closed"] = False
            if (u2_closed := job.get("u2_closed")) is not None:
                u2_closed.set()
            u2_active, u2_uncertain = android_u2.attempt_state(job.get("android_serial"), job["attempt_id"])
            if u2_active or u2_uncertain:
                outcome["resource_isolated"] = True
                self.store.update_metadata(job["task_id"], job["attempt_id"],
                                           {"android_uiautomation_stop": {"active": u2_active, "unknown": u2_uncertain}})
            outcome["execution_stopped"] = tree_confirmed and not u2_active
            terminal_receipt = self.store.finish(job["task_id"], job["attempt_id"], outcome)
            terminal_recorded = bool(terminal_receipt.get("sealed") and not terminal_receipt.get("resource_isolated"))
        except Exception as exc:
            stop_proof = tree.terminate(process)
            try:
                self.store.update_metadata(job["task_id"], job["attempt_id"], {"worker_process_stop": stop_proof})
                self.store.finish(job["task_id"], job["attempt_id"], {"status": "blocked", "reason_code": "record_unavailable",
                    "summary": type(exc).__name__, "execution_started": "unknown", "resource_isolated": True})
            except Exception:
                pass  # Existing durable intent remains nonterminal and is recovered on restart.
        finally:
            if (u2_closed := job.get("u2_closed")) is not None:
                u2_closed.set()
            if job.get("mail") is not None:
                job["mail"].close()
            pipe.close()
            lane_key = str(job.get("lane_key") or "")
            if lane_key and job.get("claim_state") == "created":
                browser_closed = bool(outcome and outcome.get("browser_closed") is True)
                stopped = not process.is_alive()
                if stopped and (tree_stopped(stop_proof) if stop_proof is not None else browser_closed):
                    self.core._web_v5.release_external(lane_key)
                else:
                    self.core._web_v5.quarantine_external(lane_key)
            with self.lock:
                self.jobs.pop(job["attempt_id"], None)
                if (device_claim := job.get("android_claim")) is not None:
                    settled = (terminal_recorded and not process.is_alive() and not outcome.get("resource_isolated")
                               and tree_stopped(stop_proof))
                    stopped = bool(tree_stopped(stop_proof) and not process.is_alive())
                    backend_state = None
                    if job["platform"] == "android":
                        serial, attempt = job["android_serial"], job["attempt_id"]
                        backend_state = lambda: android_u2.attempt_state(serial, attempt)
                    if job["platform"] in {"mac", "win"}:
                        from mino_scout.executors.desktop import get_desktop_runtime
                        # The new generation inherits a read-before-write barrier;
                        # keep exclusive device ownership only for unproved workers.
                        get_desktop_runtime().retire_worker(uncertain=not settled)
                        settled = stopped
                    device_claim.settle(isolated=not settled, stopped=stopped, backend_state=backend_state)

    def active(self):
        with self.lock:
            return [dict(run_id=job["run_id"], sn=job["sn"], platform=job["platform"]) for job in self.jobs.values()]

    def active_run_ids(self, *, execution_kind: str | None = None) -> set[str]:
        """Run ids owned by live script workers, optionally narrowed by kind.

        Debug workers stay alive between explicit commands, so their run id is a
        lifecycle fact rather than a recently-seen EXECUTE id.
        """
        with self.lock:
            return {
                str(job["run_id"])
                for job in self.jobs.values()
                if job.get("run_id")
                and (execution_kind is None or job.get("execution_kind") == execution_kind)
            }

    def connection(self, connected, generation=""):
        with self.lock:
            self._connection_generation = str(generation or "") if connected else ""
            for job in self.jobs.values():
                if not connected:
                    interrupted = job.get("connection_interrupted")
                    if interrupted is not None:
                        interrupted.set()
                    job["connection_changed"].set()
                    job["connected"].clear()
                else:
                    job["connected"].set()

    def cancel_run(self, run_id):
        with self.lock:
            attempts = {(job["task_id"], job["attempt_id"]) for job in self.jobs.values() if job["run_id"] == run_id}
            attempts.update((task_id, attempt_id) for attempt_id, (task_id, rid, _) in self._admitting.items()
                            if rid == run_id)
        for task_id, attempt_id in attempts:
            self.store.cancel(task_id, attempt_id)
            with self.lock:
                self._signal_cancel(task_id, attempt_id)

    def _signal_cancel(self, task_id, attempt_id):
        """Caller holds the manager lock and has persisted cancel intent."""
        job = self.jobs.get(attempt_id)
        if job and job["task_id"] == task_id:
            job["stop"].set()
        pending = self._admitting.get(attempt_id)
        if pending and pending[0] == task_id:
            pending[2].set()
            self.core._web_v5.wake_claim_waiters()

    @manager_scope
    def close(self):
        self._postrun_stop.set()
        self._scratch_gc_stop.set()
        closed_at = None
        with self.lock:
            jobs = list(self.jobs.values())
            if not self.closed:
                closed_at = time.monotonic()
                for job in jobs:
                    job["scout_close_at"] = closed_at
                self.closed = True  # Reject new admissions immediately.
                admissions = list(self._admitting.items())
        if closed_at is not None:
            targets = {(job["task_id"], job["attempt_id"]) for job in jobs}
            targets.update((task, attempt) for attempt, (task, _, _) in admissions)
            try:
                for task, attempt in sorted(targets):
                    remaining = closed_at + 1.0 - time.monotonic()
                    if remaining <= 0:
                        SLog.w("ScriptRecords", "退出取消意图持久化预算已用尽；继续停止剩余执行")
                        break
                    try:
                        self.store.cancel(task, attempt, timeout=min(.1, remaining))
                    except (OSError, sqlite3.Error, ValueError, RuntimeError):
                        SLog.w("ScriptRecords", "退出时无法持久化取消意图；继续停止执行并保留未证实隔离")
            finally:
                for _, (_, _, stop) in admissions:
                    stop.set()
                if admissions:
                    self.core._web_v5.wake_claim_waiters()
                for job in jobs:
                    job["stop"].set()
        deadline = time.monotonic() + 8.0
        for job in jobs:
            if (launching := job.get("launch_done")) is not None:
                launching.wait(timeout=max(0.0, deadline - time.monotonic()))
            monitor = job.get("monitor")
            if monitor and monitor is not threading.current_thread():
                monitor.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._scratch_gc_worker is not threading.current_thread():
            self._scratch_gc_worker.join(timeout=1)


def _terminate(process):
    if process.pid is not None:
        from mino_scout.runtime.worker_stop import WorkerTree
        return WorkerTree(process.pid).terminate(process)


def _worker(store_root, payload_raw, request_raw, pipe, stop, connected, connection_changed, connection_interrupted,
            launch, origin, legacy_root=None, u2_pipe=None, desktop_identity=None):
    with binding(origin, payload_raw["owner_user_id"]):
        return _worker_bound(store_root, payload_raw, request_raw, pipe, stop, connected, connection_changed,
                             connection_interrupted, launch, legacy_root, u2_pipe, desktop_identity)


def _worker_bound(store_root, payload_raw, request_raw, pipe, stop, connected, connection_changed,
                  connection_interrupted, launch, legacy_root=None, u2_pipe=None, desktop_identity=None):
    """Spawn entry point: module-level for frozen Windows/macOS launchers."""
    u2_pipe, mail_pipe = u2_pipe if isinstance(u2_pipe, tuple) else (u2_pipe, None)
    if desktop_identity is not None:
        from mino_scout.executors.desktop import get_desktop_runtime
        get_desktop_runtime().adopt_worker_identity(desktop_identity)
    if not launch.wait(15):
        pipe.close()
        for endpoint in (u2_pipe, mail_pipe):
            if endpoint is not None:
                endpoint.close()
        return
    from mino_scout.platform.android.hierarchy import bind_worker as bind_android_u2_worker
    serial = (android_device_serial(payload_raw.get("sn", ""), request_raw.get("device_hint") or {}).strip()
              if payload_raw.get("platform") == "android" else "")
    bind_android_u2_worker(u2_pipe, serial, payload_raw["run_id"], payload_raw["attempt_id"], mail_pipe=mail_pipe,
                           write_live=lambda: not stop.is_set() and connected.is_set() and not connection_changed.is_set())
    if os.name != "nt":
        os.setsid()
    parent = multiprocessing.parent_process()
    def watch_parent():
        from mino_scout.runtime.worker_stop import WorkerTree, _live
        import psutil
        tree = WorkerTree(os.getpid())
        while parent is not None and parent.is_alive():
            tree.capture()
            time.sleep(0.5)
        if parent is not None:
            stop.set()
            time.sleep(2)
            try:
                frozen = set()
                for _ in range(8):
                    tree.capture()
                    pending = [identity for identity in tree.identities.values()
                               if identity['pid'] != tree.pid and identity['pid'] not in frozen]
                    if not pending:
                        break
                    for identity in pending:
                        try:
                            target = _live(identity)
                            if target is not None:
                                target.suspend()
                                frozen.add(target.pid)
                        except (psutil.Error, OSError):
                            pass
                for identity in reversed(list(tree.identities.values())):
                    if identity['pid'] == tree.pid:
                        continue
                    try:
                        target = _live(identity)
                        if target is not None:
                            target.kill()
                    except (psutil.Error, OSError):
                        try:
                            target = _live(identity)
                            if target is not None and target.pid in frozen:
                                target.resume()
                        except (psutil.Error, OSError):
                            pass
            finally:
                os._exit(70)  # No parent remains to reap or persist a stop proof.
    threading.Thread(target=watch_parent, daemon=True, name="scout-parent-watch").start()
    from mino_scout.runtime import script_repo
    from mino_scout.server_comm.script_dispatch import _lease, _missing
    store = RecordStore(Path(store_root), legacy_root=Path(legacy_root) if legacy_root is not None else None)
    payload = P.ScriptRun(**payload_raw)
    req = P.Execute(**request_raw)
    payload.device_hint = dict(req.device_hint or {})
    root = None
    scratch = None
    outcome = None
    core = None
    entered_execution = False
    try:
        if not store.start(payload.task_id, payload.attempt_id):
            return
        if store.status(payload.task_id, payload.attempt_id)["cancel_requested"] or stop.is_set():
            outcome = {"status": "cancelled", "reason_code": "cancelled", "summary": "开始前已取消", "execution_started": "no"}
            return
        if payload.execution_kind == "native":
            from types import SimpleNamespace
            core = SimpleNamespace(node_id=store.metadata(payload.task_id, payload.attempt_id)["node_id"])
        else:
            from mino_scout.cli import build_core
            core = build_core()
        core._recording = Recorder(store, payload.task_id, payload.attempt_id)
        core._record_connection = connected
        core._record_connection_changed = connection_changed
        core._record_connection_interrupted = connection_interrupted
        from mino_scout.platform.android.hierarchy import worker_mail_call
        from mino_scout.server_comm.mail_ipc import client as mail_client
        core._mail_rpc = mail_client(worker_mail_call)

        def call(request, timeout):
            from mino_scout.server_comm.nexus_link import pipe_call
            return pipe_call(pipe, request, timeout)

        core.nexus_call = call
        def revalidate(timeout):
            # The parent constructs the real request from the immutable job
            # scope and clears the fence only on a current, strict ACK.
            return call(P.Execute(run_id=payload.task_id, step_idx=-1, sn=payload.sn,
                                  capability_id="script.lease", params={"op": "revalidate"}), timeout)

        core._record_revalidate = revalidate
        _lease(core, payload)
        missing = None if payload.execution_kind == "native" else _missing(payload.platform)
        if missing:
            outcome = {"status": "declined", "reason_code": "channel_missing", "summary": f"缺 {missing}",
                       "execution_started": "no", "failure_stage": "admission"}
            return
        if payload.execution_kind == "debug":
            from mino_scout.runtime.debug_session import run as run_debug
            entered_execution = True
            outcome = run_debug(core, payload, store, stop)
            return
        from mino_scout.runtime.workspaces import attempt_workspace
        from mino_scout.runtime.script_workspace import ScriptWorkspace
        work = attempt_workspace(store, payload.task_id, payload.attempt_id)
        scratch = ScriptWorkspace.create(store, payload.task_id, payload.attempt_id, payload.owner_user_id)
        root, payload.revision = script_repo.checkout(payload.repo_url, payload.branch, payload.revision,
                                                      destination=scratch.path / "source")
        output = work / "output"
        output.mkdir(exist_ok=True)
        os.chdir(output)
        store.update_metadata(payload.task_id, payload.attempt_id,
                              {"execution_workspace": str(work), "output_workspace": str(output), "revision": payload.revision,
                               "scratch_checkout": {"workspace_id": scratch.path.name, "phase": "execution"}})
        if payload.execution_kind == "native":
            from mino_scout.runtime.native_web import run
            outcome = run(payload, root, output, store, stop, connection_interrupted)
            return
        payload.script_path = script_repo.locate_script(root, payload.case_id, payload.script_path)
        payload.device_hint = dict(req.device_hint or {})
        entered_execution = True
        from mino_scout.runtime import script_exec
        outcome = script_exec.run(core, payload, root, deadline=time.monotonic() + payload.execution_timeout_sec, stop=stop)
    except BaseException as exc:
        outcome = {"status": str(getattr(exc, "status", "declined" if isinstance(exc, ValueError) else "fail")),
                   "reason_code": str(getattr(exc, "code", "") or getattr(exc, "reason_code", "") or "worker_failed"),
                   "summary": str(scrub(str(exc)))[:2000], "execution_started": "unknown" if entered_execution else "no",
                   "resource_isolated": entered_execution, "failure_stage": "execution" if entered_execution else "admission"}
    finally:
        if scratch is not None:
            scratch.cleanup()
        if payload.platform == "ios":
            from mino_scout.platform.ios.wda_reach import stop_iproxy
            stop_iproxy()
        if payload.platform == "web" and payload.execution_kind != "native":
            try:
                from mino_scout.platform.web.playwright_hub import get_hub
                closed = get_hub().shutdown_thread()
                if outcome is not None:
                    outcome["browser_closed"] = closed is True
                    if closed is not True:
                        outcome["resource_isolated"] = True
            except Exception:
                if outcome is not None:
                    outcome.update(browser_closed=False, resource_isolated=True)
        try:
            pipe.send({"kind": "result", "outcome": outcome or {"status": "blocked", "reason_code": "worker_interrupted", "summary": "执行未完成"}})
        finally:
            pipe.close()
            for endpoint in (u2_pipe, mail_pipe):
                if endpoint is not None:
                    endpoint.close()
