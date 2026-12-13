"""Durable, account-isolated recipes. Callbacks perform fixed Scout actions only."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from dataclasses import dataclass
import json
import sqlite3
import time
from typing import Callable

from mino_scout.runtime.asset_cache import AssetCache
from mino_scout.runtime.secret_redaction import sanitize
from mino_scout.server_comm.protocol import execution_digest


@contextmanager
def _locked(cache, key, case, deadline):
    directory = cache.root / 'recipe-locks'
    directory.mkdir(exist_ok=True, mode=0o700)
    handle = None
    try:
        while handle is None:
            case._guard()
            handle = cache._scratch_lock(directory / (key + '.lock'))
            if handle is None:
                if time.monotonic() >= deadline:
                    from mino_scout.runtime.script_contract import ScriptAbort
                    raise ScriptAbort('原配方仍在执行，不能重入', reason_code='recipe_busy', status='blocked')
                time.sleep(.05)
        yield
    finally:
        if handle is not None:
            handle.close()


@dataclass(frozen=True)
class RecipeRead:
    phase: object
    job_id: object = None
    snapshot: dict | None = None


class Preparation:
    def __init__(self, case):
        self.case = case

    def _read(self, inspect, state):
        from mino_scout.runtime.script_contract import ScriptAbort
        case = self.case
        before = len(case._successful_actions)
        serial = case._event_serial
        previous = case._recipe_inspecting
        case._recipe_inspecting = True
        try:
            read = inspect(deepcopy(state))
        finally:
            case._recipe_inspecting = previous
        if len(case._successful_actions) != before:
            raise ScriptAbort('配方 inspect 只能读取，不得提交写操作', reason_code='recipe_inspection_wrote', status='blocked')
        if not isinstance(read, RecipeRead):
            raise ValueError('recipe_inspection_receipt_required')
        phase, record = case._signal(read.phase)
        if case._observations[record['observation_id']].get('serial', 0) <= serial:
            raise ValueError('recipe_fresh_observation_required')
        if phase not in {'absent', 'pending', 'ready', 'complete', 'failed', 'clean'}:
            raise ValueError('recipe_phase_invalid')
        result = {'phase': phase, 'observation_id': record['observation_id'], 'job_id': '', 'snapshot': {}}
        if read.job_id is not None:
            result['job_id'], job_record = case._signal(read.job_id)
            if case._observations[job_record['observation_id']].get('serial', 0) <= serial or job_record['app'] != record['app']:
                raise ValueError('recipe_fresh_job_observation_required')
            if not isinstance(result['job_id'], str) or not result['job_id'] or len(result['job_id']) > 2000:
                raise ValueError('recipe_job_identity_invalid')
        for name, signal in (read.snapshot or {}).items():
            result['snapshot'][name], snap_record = case._signal(signal)
            if case._observations[snap_record['observation_id']].get('serial', 0) <= serial:
                raise ValueError('recipe_fresh_snapshot_required')
        # Refuse to persist a value that the normal evidence redactor treats as a secret.
        if sanitize(result) != result:
            raise ValueError('recipe_secret_checkpoint_forbidden')
        return result

    def run(self, recipe_id: str, *, version: str, account_ref: str, inspect: Callable,
            prepare: Callable, resume: Callable | None = None, original_task_id: str = '',
            timeout_ms: int = 30000, interval_ms: int = 300) -> dict:
        return self._operate(recipe_id, version=version, account_ref=account_ref, inspect=inspect,
                             prepare=prepare, resume=resume, original_task_id=original_task_id,
                             timeout_ms=timeout_ms, interval_ms=interval_ms)

    def cleanup(self, recipe_id: str, *, version: str, account_ref: str, inspect: Callable,
                restore: Callable, original_task_id: str = '', timeout_ms: int = 30000,
                interval_ms: int = 300) -> dict:
        return self._operate(recipe_id, version=version, account_ref=account_ref, inspect=inspect,
                             restore=restore, original_task_id=original_task_id,
                             timeout_ms=timeout_ms, interval_ms=interval_ms)

    def _operate(self, recipe_id, *, version, account_ref, inspect, original_task_id,
                 timeout_ms, interval_ms, prepare=None, resume=None, restore=None):
        from mino_scout.runtime.script_contract import ScriptAbort
        case = self.case
        if case._recipe_inspecting:
            raise ValueError('recipe_inspection_reentry_forbidden')
        if any(not isinstance(v, str) or not 1 <= len(v) <= 200 for v in (recipe_id, version, account_ref)):
            raise ValueError('recipe_identity_required')
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 600000 or type(interval_ms) is not int or not 1 <= interval_ms <= 10000:
            raise ValueError('recipe_wait_invalid')
        if account_ref not in {str(getattr(a, 'id', '') or getattr(a, 'account_id', '')) for a in case._accounts_by_slot.values()}:
            raise ValueError('recipe_account_lease_required')
        contract = case._execution_contract
        if not contract:
            raise ValueError('recipe_formal_contract_required')
        owner = case._recipe_owner
        if not owner:
            raise ValueError('recipe_owner_required')
        origin = contract.get('resume_origin')
        if origin:
            if account_ref != origin['account_ref'] or original_task_id and original_task_id != origin['task_id']:
                raise ValueError('recipe_resume_origin_mismatch')
            original_task_id = origin['task_id']
        identity = {'recipe_id': recipe_id, 'version': version, 'account_ref': account_ref,
                    'target': {k: v for k, v in contract['target'].items() if k != 'sn'},
                    'inputs_hash': contract['inputs_hash'], 'script_commit': contract['script_commit']}
        # Version is fixed script release identity; changing any callback also changes its fingerprint.
        callbacks = {'inspect': inspect, **({'prepare': prepare} if prepare else {}),
                     **({'resume': resume} if resume else {}), **({'restore': restore} if restore else {})}
        if any(not callable(fn) for fn in callbacks.values()):
            raise ValueError('recipe_callback_invalid')
        cache = AssetCache(owner)
        key = execution_digest({'recipe_id': recipe_id, 'account_ref': account_ref,
                                'target': identity['target'], 'inputs_hash': identity['inputs_hash']})
        if key not in case._recipe_results and len(case._recipe_results) >= 100:
            raise ValueError('recipe_run_limit')
        deadline = time.monotonic() + timeout_ms / 1000
        with _locked(cache, key, case, deadline), sqlite3.connect(cache.root / 'preparations.sqlite') as db:
            db.execute('CREATE TABLE IF NOT EXISTS recipes (id TEXT PRIMARY KEY, body TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS recipe_events (id TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(id, seq))')
            row = db.execute('SELECT body FROM recipes WHERE id=?', (key,)).fetchone()
            if row:
                state = json.loads(row[0])
                if state['identity'] != identity or original_task_id and original_task_id != state['original_task_id']:
                    raise ValueError('recipe_checkpoint_identity_locked')
            else:
                if restore:
                    raise ValueError('recipe_cleanup_checkpoint_missing')
                if original_task_id and original_task_id != case._task_id:
                    raise ValueError('recipe_original_checkpoint_required')
                state = {'identity': identity, 'original_task_id': original_task_id or case._task_id, 'original_attempt_id': case._recorder.attempt_id if case._recorder else '',
                         'status': 'new', 'prepare_started': False, 'resume_started': False, 'business_status': 'unknown', 'job_id': '', 'snapshot': {}, 'history': [], 'cleanup_status': 'not_started'}

            if origin and (state['original_task_id'] != origin['task_id'] or state['original_attempt_id'] != origin['attempt_id'] or state['job_id'] != origin['job_id']):
                raise ValueError('recipe_resume_checkpoint_mismatch')
            if case._recorder is None:
                raise ValueError('recipe_record_required')
            original = case._recorder.store.metadata(state['original_task_id'], state['original_attempt_id'])
            if original.get('owner_user_id') != owner:
                raise ValueError('recipe_original_owner_mismatch')

            case._recipe_results[key] = {'recipe_id':recipe_id, 'account_ref':account_ref, 'identity_hash':execution_digest(identity),
                'status':'in_progress', 'cleanup_status':state['cleanup_status'], 'original_task_id':state['original_task_id'], 'job_id':state['job_id']}

            def save(status, fact=None):
                state['status'] = status
                if fact:
                    if state['job_id'] and fact['job_id'] and state['job_id'] != fact['job_id']:
                        raise ScriptAbort('必须核对原生成任务，不能替换 job', reason_code='recipe_job_mismatch', status='blocked')
                    state['job_id'] = fact['job_id'] or state['job_id']
                state['history'].append({'at': time.time(), 'status': status,
                    'observation_id': fact['observation_id'] if fact else ''})
                event = state['history'][-1]
                seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM recipe_events WHERE id=?', (key,)).fetchone()[0]
                db.execute('INSERT INTO recipe_events VALUES (?,?,?)', (key,seq,json.dumps(event)))
                state['history_total'] = seq
                state['history'] = state['history'][-100:]
                raw = json.dumps(state, ensure_ascii=False, allow_nan=False)
                if len(raw.encode()) > 65536:
                    raise ValueError('recipe_checkpoint_too_large')
                db.execute('INSERT INTO recipes VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body', (key, raw))
                db.commit()
                case._recipe_results[key] = {'recipe_id': recipe_id, 'account_ref': account_ref,
                    'identity_hash': execution_digest(identity), 'status': status, 'cleanup_status': state['cleanup_status'],
                    'original_task_id': state['original_task_id'], 'job_id': state['job_id']}

            def write(status, callback):
                state['prepare_started' if status == 'prepare_in_flight' else 'resume_started' if status == 'resume_in_flight' else 'cleanup_started'] = True
                save(status)
                try:
                    callback(deepcopy(state))
                except BaseException:
                    save(status + '_unknown')
                    raise

            while True:
                case._guard()
                fact = self._read(inspect, state)
                if state['job_id'] and fact['job_id'] and fact['job_id'] != state['job_id']:
                    save('identity_conflict')
                    raise ScriptAbort('配方观察不是原生成任务', reason_code='recipe_job_mismatch', status='blocked')
                state['business_status'] = fact['phase'] if not restore else state['business_status']
                if restore:
                    if fact['phase'] == 'clean':
                        state['cleanup_status'] = 'complete'
                        save('cleaned', fact)
                        return deepcopy(state)
                    if state['cleanup_status'] == 'not_started':
                        state['cleanup_status'] = 'in_flight'
                        write('cleanup_in_flight', restore)
                        continue
                    # A lost cleanup acknowledgement is reconciled by reads, never blind replay.
                elif fact['phase'] in {'complete', 'ready'}:
                    if fact['phase'] == 'complete' or resume is None:
                        save('complete' if fact['phase'] == 'complete' else 'ready', fact)
                        return deepcopy(state)
                    if not state['resume_started']:
                        save('ready', fact)
                        write('resume_in_flight', resume)
                        continue
                elif fact['phase'] == 'failed':
                    save('business_failed', fact)
                    return deepcopy(state)
                elif fact['phase'] == 'absent' and not state['prepare_started'] and state['status'] == 'new':
                    state['snapshot'] = fact['snapshot']
                    save('prepared_snapshot', fact)
                    write('prepare_in_flight', prepare)
                    continue
                # Every other interrupted state polls the same object, including absent-after-write.
                if fact['phase'] == 'pending':
                    save('waiting', fact)
                elif state['status'] == 'new':
                    save('waiting', fact)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if restore:
                        state['cleanup_status'] = 'unknown'
                    save('cleanup_unknown' if restore else 'resume_unknown' if state['resume_started'] else 'waiting', fact)
                    return deepcopy(state)
                case.scout.wait(min(interval_ms, max(1, int(remaining * 1000))))
