#!/usr/bin/env python3
"""Disposable Scout evidence index and navigation diagnostics; no live device."""
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.executors.playwright_executor import PlaywrightExecutor
from mino_scout.runtime.execution_boundary import normalize_ui_result
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.write_failure_origin import origin
from mino_scout.schemas import EventStatus, PlanEvent


def main():
    class Hub:
        def open_tab(self, *args, **kwargs):
            raise TimeoutError('Page.goto timeout: password-private https://fixture.invalid?token=secret-value')
    event = PlanEvent(seq=199, capability_id='open_tab', params={'url': 'https://fixture.invalid'})
    result = PlaywrightExecutor()._open_tab(event, Hub(), 'web-fixture', 'fixture', '', time.time())
    result = normalize_ui_result(result, capability_id='open_tab', run_id='fixture', step_idx=199)
    assert result.status is EventStatus.BLOCKED
    assert result.raw_response['execution_control']['resource_isolated'] is True
    assert result.raw_response['executor_failure'] == {'contract': 'executor_failure.v1', 'phase': 'open_tab', 'category': 'timeout'}
    assert 'private' not in str(result.raw_response) and 'secret' not in str(result.raw_response)
    data = {'action_seq': 199, 'capability_id': 'open_tab', 'elapsed_ms': 60672,
            'reason_code': 'write_outcome_unknown', 'data': result.raw_response}
    assert origin('tool/call', data, 1, {}) is None
    assert origin('tool/result', {'data': {'execution': {'execution_started': 'unknown'}}}, 1, {}) is None
    with tempfile.TemporaryDirectory(prefix='scout-write-origin-') as root:
        store = RecordStore(Path(root))
        store.create('fixture', 'attempt', {'execution_kind': 'debug', 'run_id': 'fixture',
                     'session_id': 'attempt', 'debug_last_command': {'request_id': 'original-owner-login'}}, 'hash')
        store.start('fixture', 'attempt')
        seq = store.append('fixture', 'attempt', 'tool/result', data)
        summary = store.status('fixture', 'attempt')
        first = summary['first_unknown_write']
        assert first['event_seq'] == seq and first['action_seq'] == 199
        assert first['request_id'] == 'original-owner-login' and first['executor_failure']['category'] == 'timeout'
        store.update_metadata('fixture', 'attempt', {'debug_last_command': {'request_id': 'later-read'}})
        store.append('fixture', 'attempt', 'tool/result', {**data, 'action_seq': 200})
        assert store.status('fixture', 'attempt')['first_unknown_write'] == first
        try:
            store.update_metadata('fixture', 'attempt', {'first_unknown_write': {}})
        except ValueError as exc:
            assert str(exc) == 'write_failure_origin_immutable'
        else:
            raise AssertionError('original write reference was replaceable')
        store.finish('fixture', 'attempt', {'status': 'cancelled', 'resource_isolated': True,
                                          'execution_started': 'unknown', 'summary': 'closed'})
        final = store.status('fixture', 'attempt')
        assert final['first_unknown_write'] == first and final['sealed'] and final['resource_isolated']
        assert final['assertions']['total'] == 0
        assert store.metadata('fixture', 'attempt')['first_unknown_write'] == first
        store.create('large', 'attempt-large', {'debug_last_command': {'request_id': 'large-original'}}, 'hash-large')
        store.start('large', 'attempt-large')
        large_seq = Recorder(store, 'large', 'attempt-large').append('tool/result', {**data, 'large_payload': 'x' * 300000})
        indexed = store.status('large', 'attempt-large')['first_unknown_write']
        assert indexed['event_seq'] == large_seq and indexed['action_seq'] == 199
        assert indexed['request_id'] == 'large-original' and indexed['executor_failure']['category'] == 'timeout'
        events = store.events('large', 'attempt-large')['items']
        assert any(e['type'] == 'tool/result' and e['payload'].get('detail_in_artifact') for e in events)

    print('PASS: original unknown-write event/request retained through later fragments and sealing; open_tab timeout category; unchanged isolation/no assertions; no live writes.')


if __name__ == '__main__':
    main()
