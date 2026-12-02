"""First uncertain-write reference; no verdict, release or replay decision."""
from __future__ import annotations


def origin(event_type, data, seq, metadata):
    if event_type != 'tool/result' or not isinstance(data, dict):
        return None
    raw = data.get('data') if isinstance(data.get('data'), dict) else {}
    execution = raw.get('execution') if isinstance(raw.get('execution'), dict) else {}
    control = raw.get('execution_control') if isinstance(raw.get('execution_control'), dict) else {}
    reason = control.get('reason_code') or execution.get('reason_code') or data.get('reason_code')
    if reason not in {'write_outcome_unknown', 'api_write_outcome_unknown'}:
        return None
    command = metadata.get('debug_last_command') or {}
    result = {'event_seq': seq, 'action_seq': data.get('action_seq'),
              'capability_id': str(data.get('capability_id') or '')[:128],
              'request_id': str(command.get('request_id') or '')[:128],
              'reason_code': reason, 'execution_started': execution.get('execution_started', 'unknown'),
              'phase': str(execution.get('phase') or '')[:80],
              'elapsed_ms': data.get('elapsed_ms'),
              'source_ref': str(data.get('source_ref') or '')[:128],
              'source_hash': str(data.get('source_hash') or '')[:128]}
    failure = raw.get('executor_failure')
    if isinstance(failure, dict) and failure.get('contract') == 'executor_failure.v1':
        result['executor_failure'] = {k: str(failure.get(k) or '')[:80] for k in ('contract', 'phase', 'category')}
    return result
