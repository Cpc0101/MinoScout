"""Phase checkpoints are evidence, not substitute assertions or automatic write retries."""
from contextlib import AbstractContextManager
from copy import deepcopy
import hashlib
import json
import re
import time
import math
import uuid
from contextlib import contextmanager

from mino_scout.runtime.records import scrub


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def tables(db):
    db.execute('CREATE TABLE IF NOT EXISTS flow_phases (attempt_id TEXT, logical_key TEXT, name TEXT, data TEXT, PRIMARY KEY(attempt_id,logical_key))')
    db.execute('CREATE TABLE IF NOT EXISTS flow_leases (scope_key TEXT PRIMARY KEY, owner TEXT, expires REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS flow_blocks (scope_key TEXT PRIMARY KEY, data TEXT)')


def project(db, attempt):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='flow_phases'").fetchone():
        return []
    rows = [json.loads(row[0]) for row in db.execute('SELECT data FROM flow_phases WHERE attempt_id=? ORDER BY rowid DESC LIMIT 64', (attempt,))]
    return [{k: row[k] for k in ('name', 'logical_key', 'state', 'reason_code', 'error_class', 'started_at',
             'finished_at', 'duration_ms', 'request_id', 'observation_id', 'artifact_ref') if k in row} for row in rows]


class CaseFlow:
    def __init__(self, case, payload):
        self.case = case
        self.inputs = deepcopy(getattr(payload, 'inputs', {}) or {})
        self.budgets = dict(getattr(payload, 'phase_budgets', {}) or {})
        self.variant_id = str(getattr(payload, 'matrix_variant_id', '') or '')
        self.deadline = 0
        self.active = ''

    def _abort(self, code, message, details=None):
        from mino_scout.runtime.script_contract import ScriptAbort
        error = ScriptAbort(message, reason_code=code, status='blocked', details=details or {})
        self.case._latched_error = self.case._latched_error or error
        raise error

    def identity(self, *, shared=False):
        case = self.case
        accounts = {k: getattr(v, 'account_id', getattr(v, 'id', '')) for k, v in case._accounts_by_slot.items()}
        hint = {k: v for k, v in case._hint.items() if not k.startswith('_') and k not in {'run_id', 'attempt_id', 'session_id'}}
        value = {'owner': case._recipe_owner, 'target': hint, 'accounts': accounts,
                 'app_id': case.app_id, 'environment': case.env, 'platform': case._platform, 'sn': case._sn,
                 'source_hash': case._source_hash, 'script': case._script_path,
                 'tested_build': getattr(case, '_tested_build', ''), 'context': self.inputs,
                 'version': getattr(case, '_flow_version', '') or self._workspace_version()}
        if not shared:
            value.update(case_id=case._case_id, matrix_variant_id=self.variant_id, inputs=self.inputs)
        return value

    def _workspace_version(self):
        from mino_scout.runtime.workspaces import source_snapshot
        return source_snapshot(self.case.workspace)[2]

    @contextmanager
    def _shared_lease(self, recorder, key):
        token = uuid.uuid4().hex
        end = time.monotonic() + 300
        while True:
            self.case._guard()
            with recorder.store._db(recorder.task_id) as db:
                tables(db)
                db.execute('BEGIN IMMEDIATE')
                db.execute('DELETE FROM flow_leases WHERE expires<?', (time.time(),))
                remaining = max(300, (self.case.deadline - time.monotonic()) if self.case.deadline else 3600)
                db.execute('INSERT OR IGNORE INTO flow_leases VALUES(?,?,?)', (key, token, time.time()+remaining+30))
                acquired = db.execute('SELECT owner FROM flow_leases WHERE scope_key=?', (key,)).fetchone()[0] == token
            if acquired:
                break
            if time.monotonic() >= end:
                self._abort('shared_precondition_wait_timeout', '共同前置检查尚未完成')
            time.sleep(0.1)
        try:
            yield
        finally:
            import sys
            active_error = sys.exc_info()[0] is not None
            try:
                with recorder.store._db(recorder.task_id) as db:
                    db.execute('DELETE FROM flow_leases WHERE scope_key=? AND owner=?', (key, token))
            except Exception:
                if not active_error:
                    raise


    def probe(self, fn, *args):
        case = self.case
        case._guard()
        if case._latched_error or case._debug_write_error:
            raise case._latched_error or case._debug_write_error
        previous = getattr(case, '_recipe_inspecting', False)
        case._recipe_inspecting = True
        try:
            return fn(*args)
        finally:
            case._recipe_inspecting = previous

    def validate_inputs(self, schema):
        from jsonschema import validate, ValidationError, SchemaError
        def check(value):
            if isinstance(value, dict):
                if any(k in value and (not isinstance(value[k], str) or not value[k].startswith('#')) for k in ('$ref', '$dynamicRef')):
                    raise ValueError('input_schema_external_reference')
                for item in value.values():
                    check(item)
            elif isinstance(value, list):
                for item in value:
                    check(item)
        if len(json.dumps(schema).encode()) > 65536:
            raise ValueError('input_schema_too_large')
        check(schema)
        try:
            validate(self.inputs, schema)
        except (ValidationError, SchemaError) as exc:
            self._abort('input_precondition_failed', str(exc.message)[:500])
        return deepcopy(self.inputs)

    def progress(self, name, observation, *, max_no_progress=2):
        """Consume a fresh registered read and count unchanged semantic facts."""
        self._name(name)
        case = self.case
        case._guard()
        if not case.authoring:
            self._abort('locator_exploration_denied', '正式执行不能启用调查探索')
        if case._debug_write_error or case._latched_error:
            raise case._debug_write_error or case._latched_error
        if type(max_no_progress) is not int or not 1 <= max_no_progress <= 10:
            raise ValueError('investigation_progress_budget_invalid')
        value, registered = case._signal(observation)
        from mino_scout.runtime.investigation_progress import fingerprint
        current = fingerprint(value)
        gates = getattr(case, '_investigation_progress', None)
        if gates is None:
            gates = case._investigation_progress = {}
        prior = gates.get(name)
        streak = prior['streak'] + 1 if prior and prior['fingerprint'] == current else 0
        if prior and prior['observation_id'] == registered['observation_id']:
            raise ValueError('investigation_progress_observation_reused')
        if prior and prior['limit'] != max_no_progress:
            raise ValueError('investigation_progress_budget_locked')
        row = {'fingerprint': current, 'streak': streak, 'limit': max_no_progress,
               'observation_id': registered['observation_id']}
        gates[name] = row
        if case._recorder:
            case._recorder.append('investigation/progress', {'name': name, **row})
        if streak >= max_no_progress:
            self._abort('investigation_no_progress', '调查没有新增业务事实，停止当前路径',
                        {'name': name, **row})
        return {'new_fact': streak == 0, 'remaining': max_no_progress - streak}

    def calibration_context(self, observation, *, path_id, uncertainty, role, tenant, locale, feature_flags):
        """Bind condition readbacks without changing the business observation's value."""
        case = self.case
        case._guard()
        if case._debug_write_error or case._latched_error:
            raise case._debug_write_error or case._latched_error
        _, business = case._signal(observation)
        target = (case._execution_contract or {}).get('target')
        if not target or not case._tested_build or case._tested_build != target.get('build'):
            self._abort('tested_build_unverified', '校准需正式目标及实际构建')
        context = {k: target[k] for k in ('app_id', 'platform', 'environment', 'surface', 'build')}
        observation_ids = {}
        for name, signal in {'role': role, 'tenant': tenant, 'locale': locale, 'feature_flags_hash': feature_flags}.items():
            value, record = case._signal(signal)
            native = case._observations[record['observation_id']]
            identity = case._observations[business['observation_id']].get('identity', {})
            if record['app'] != business['app'] or native.get('identity', {}) != identity:
                self._abort('observation_value_mismatch', '条件与业务观察来自不同应用身份')
            if name == 'feature_flags_hash':
                from mino_scout.runtime.investigation_progress import fingerprint
                if not isinstance(value, (dict, list)):
                    self._abort('observation_insufficient', '功能开关必须是完整实际读取的对象或列表')
                fingerprint({'feature_flags': value})
                from mino_scout.server_comm.protocol import execution_digest
                context[name] = execution_digest(value)
            else:
                if not isinstance(value, str) or not value.strip() or value.strip().lower() in {'unknown', 'unverified', '?'}:
                    self._abort('observation_insufficient', '角色／租户／语言必须来自真实读取')
                context[name] = value.strip()
            observation_ids[name] = record['observation_id']
        from mino_scout.server_comm.protocol import execution_digest
        context.update(path_id=path_id, uncertainty=uncertainty, inputs_hash=execution_digest(self.inputs))
        if context['inputs_hash'] != case._execution_contract.get('inputs_hash'):
            self._abort('observation_value_mismatch', '输入与正式契约不一致')
        if any(not isinstance(v, str) or (k != 'surface' and not v.strip()) or len(v) > 256 for k, v in context.items()):
            self._abort('observation_insufficient', '校准条件不完整')
        native = case._observations[business['observation_id']]
        native['calibration_scope'] = deepcopy(context)
        native['calibration_condition_observations'] = observation_ids
        if case._recorder:
            case._recorder.append('investigation/context', {'observation_id': business['observation_id'],
                                  'scope': context, 'condition_observations': observation_ids})
        return observation

    def require(self, name, probe, *, expected=True, shared=False):
        """Cache only observed blockers, scoped to this task, target and account."""
        self._name(name)
        recorder = self.case._recorder
        key = digest([self.identity(shared=shared), name, expected])
        if shared and recorder:
            with self._shared_lease(recorder, key):
                return self._require(name, probe, expected, recorder, key, True)
        return self._require(name, probe, expected, recorder, key, False)

    def _require(self, name, probe, expected, recorder, key, shared):
        self.case._guard()
        if shared and recorder:
            with recorder.store._db(recorder.task_id) as db:
                tables(db)
                found = db.execute('SELECT data FROM flow_blocks WHERE scope_key=?', (key,)).fetchone()
            if found:
                block = json.loads(found[0])
                self._abort('shared_precondition_blocked', block['message'], {'evidence_ref': block['evidence_ref']})
        signal = self.probe(probe)
        value, observation = self.case._signal(signal)
        if type(value) is type(expected) and value == expected:
            return signal
        message = '前置条件未满足: ' + name
        evidence = {'task_id': recorder.task_id, 'attempt_id': recorder.attempt_id,
                    'observation_id': observation['observation_id']} if recorder else {}
        if shared and recorder:
            with recorder.store._db(recorder.task_id) as db:
                tables(db)
                db.execute('INSERT OR IGNORE INTO flow_blocks VALUES(?,?)', (key, json.dumps({'message': message, 'evidence_ref': evidence})))
        self._abort('environment_precondition_failed', message, {'evidence_ref': evidence})

    @staticmethod
    def _name(name):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', name):
            raise ValueError('phase_name_invalid')

    def phase(self, name, *, inputs=None, timeout_sec=None):
        self._name(name)
        return Phase(self, name, inputs, timeout_sec)

    def wait_until(
        self,
        predicate,
        *,
        timeout_sec: float = 60.0,
        interval_sec: float = 1.0,
        progress_interval_sec: float = 10.0,
        label: str = "wait",
        on_progress=None,
    ):
        """Poll a read-only predicate with automatic throttled script/note heartbeats.

        Respects case stop/deadline guards, never collides with the reserved ``phase``
        note keyword, and returns ``(matched: bool, last_value)`` without inventing PASS.
        """
        if not callable(predicate):
            raise ValueError("wait_predicate_not_callable")
        if type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or not 0 < timeout_sec <= 3600:
            raise ValueError("wait_timeout_invalid")
        if type(interval_sec) not in (int, float) or not math.isfinite(interval_sec) or not 0.1 <= interval_sec <= 60:
            raise ValueError("wait_interval_invalid")
        if (type(progress_interval_sec) not in (int, float)
                or not math.isfinite(progress_interval_sec)
                or not 2.0 <= progress_interval_sec <= 300):
            raise ValueError("wait_progress_interval_invalid")
        tag = str(label or "wait").strip()[:80] or "wait"
        started = time.monotonic()
        deadline = started + float(timeout_sec)
        case_deadline = getattr(self.case, "deadline", None)
        if isinstance(case_deadline, (int, float)) and case_deadline > 0:
            deadline = min(deadline, float(case_deadline))
        last_note_at = started
        attempt = 0
        last_value = None
        stop_ev = getattr(self.case, "stop", None)
        while True:
            self.case._guard()
            attempt += 1
            last_value = predicate()
            if last_value:
                return True, last_value
            now = time.monotonic()
            if now >= deadline:
                return False, last_value
            if now - last_note_at >= float(progress_interval_sec):
                last_note_at = now
                extra = {}
                if callable(on_progress):
                    try:
                        detail = on_progress(last_value)
                        if isinstance(detail, dict):
                            extra = {str(k): v for k, v in detail.items() if str(k) != "phase"}
                    except Exception:
                        extra = {}
                try:
                    self.case.nexus.note(
                        f"Waiting: {tag}",
                        progress_phase=tag,
                        elapsed_ms=int((now - started) * 1000),
                        attempt=attempt,
                        **extra,
                    )
                except Exception:
                    pass
            sleep_for = min(float(interval_sec), max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                return False, last_value
            if stop_ev is not None and hasattr(stop_ev, "wait"):
                if stop_ev.wait(sleep_for):
                    self.case._guard()
                    return False, last_value
            else:
                time.sleep(sleep_for)


class Phase(AbstractContextManager):
    def __init__(self, flow, name, inputs, timeout):
        self.flow, self.name, self.inputs = flow, name, inputs
        self.timeout = timeout if timeout is not None else flow.budgets.get(name, 0)
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or not 0 <= self.timeout <= 86400:
            raise ValueError('phase_timeout_invalid')
        self.row = None
        self.previous = None
        self.done = False

    def __enter__(self):
        flow, case = self.flow, self.flow.case
        case._guard()
        if flow.active:
            raise ValueError('phase_nested_not_supported')
        key = digest([flow.identity(), self.name, self.inputs])
        recorder = case._recorder
        if recorder:
            parent = case._source_context.get('parent_task_id') if case._source_context.get('purpose') == 'resume' else recorder.task_id
            try:
                with recorder.store._db(parent) as db:
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='flow_phases'").fetchone():
                        candidates = []
                    else:
                        candidates = db.execute('SELECT p.data,a.state,a.resource_isolated,a.metadata FROM flow_phases p JOIN attempts a ON a.attempt_id=p.attempt_id WHERE p.logical_key=? ORDER BY a.created_at DESC', (key,)).fetchall()
                    for raw, state, isolated, metadata in candidates:
                        old = json.loads(raw)
                        if old['state'] in {'completed', 'reconciled'} and not isolated:
                            if old.get('attempt_id') != recorder.attempt_id and (state not in {'pass', 'fail', 'blocked', 'declined', 'skipped', 'cancelled'} or json.loads(metadata).get('execution_stopped') is not True or json.loads(metadata).get('browser_closed') is False):
                                continue
                            self.previous = old
                            break
            except FileNotFoundError:
                pass
        started = time.time()
        self.row = {'name': self.name, 'logical_key': key, 'state': 'running', 'started_at': started,
                    'request_id': getattr(case, '_debug_request_id', ''), 'reason_code': '', 'error_class': '',
                    'task_id': case._task_id, 'attempt_id': recorder.attempt_id if recorder else case.session_id}
        flow.active = self.name
        flow.deadline = time.monotonic() + self.timeout if self.timeout else 0
        self._emit()
        return self

    def _emit(self):
        recorder = self.flow.case._recorder
        if recorder:
            recorder.append('flow/phase', self.row)

    def complete(self, *, outputs=None, evidence):
        self.flow.case._guard()
        if self.done or self.row is None or self.flow.active != self.name:
            raise ValueError('phase_already_completed_or_inactive')
        value, observation = self.flow.case._signal(evidence)
        outputs = scrub(outputs or {})
        if not isinstance(outputs, dict) or len(json.dumps(outputs).encode()) > 16384:
            raise ValueError('phase_outputs_invalid')
        self.row.update(state='completed', outputs=outputs, observation_id=observation['observation_id'])
        self.done = True
        return deepcopy(outputs)

    def reconcile(self, probe, *, expected):
        """Use old IDs only after a fresh read; never rerun their write operation."""
        if not self.previous:
            return None
        evidence = self.flow.probe(probe, deepcopy(self.previous.get('outputs') or {}))
        self.flow.case.expect.assert_equal(evidence, expected, '恢复阶段需重新读取业务状态')
        self.complete(outputs=self.previous.get('outputs'), evidence=evidence)
        self.row['state'] = 'reconciled'
        return deepcopy(self.previous.get('outputs') or {})

    def __exit__(self, exc_type, error, traceback):
        flow = self.flow
        flow.deadline, flow.active = 0, ''
        latched = flow.case._debug_write_error or flow.case._latched_error
        if latched and (getattr(latched, 'reason_code', '') in {'write_outcome_unknown', 'api_write_outcome_unknown'} or (getattr(latched, 'details', {}) or {}).get('resource_isolated')):
            error = latched
        else:
            error = error or latched
        if error:
            details = getattr(error, 'details', {}) or {}
            unknown = getattr(error, 'reason_code', '') in {'write_outcome_unknown', 'api_write_outcome_unknown'} or details.get('execution_started') == 'unknown' or details.get('resource_isolated')
            self.row.update(state='unknown' if unknown else 'blocked' if getattr(error, 'status', '') == 'blocked' else 'failed',
                            reason_code=getattr(error, 'reason_code', '') or 'script_failed',
                            error_class='unknown_write' if unknown else 'input' if 'input' in getattr(error, 'reason_code', '') else 'environment' if 'precondition' in getattr(error, 'reason_code', '') else 'observation_timeout' if 'timeout' in getattr(error, 'reason_code', '') else 'business' if getattr(error, 'status', '') == 'fail' else 'infrastructure' if 'transport' in getattr(error, 'reason_code', '') else 'execution')
        elif not self.done:
            self.row['state'] = 'observed'
        self.row.update(finished_at=time.time(), duration_ms=int((time.time()-self.row['started_at'])*1000))
        recorder = flow.case._recorder
        try:
            if recorder and self.row.get('outputs'):
                artifact = recorder.store.artifact(recorder.task_id, recorder.attempt_id,
                    json.dumps(scrub(self.row), ensure_ascii=False).encode(), 'application/json')
                self.row['artifact_ref'] = artifact
            self._emit()
        except Exception:
            if error is None:
                raise
            # Preserve the original business/write-unknown exception.

        return False
