#!/usr/bin/env python3
"""Disposable debug worker and mocked OTP regression; no device or mailbox access."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from check_case_lifecycle import prepare, record, wait_for, Channel, HEADER
    from mino_scout.runtime import debug_session, debug_commands
    from mino_scout.runtime.records import RecordStore
    from mino_scout.runtime.case_dependencies import admission_check
    from mino_scout.runtime.probe_contract import signals
    from mino_scout.plugins.capabilities import gmail_capabilities, validate_otp
    from mino_scout.plugins import service, state
    from mino_scout.server_comm import protocol as P
    with tempfile.TemporaryDirectory(prefix='mino-probe-fixture-') as folder:
        base = Path(folder); root = base / 'repo'; prepare(root)
        (root / 'probes').mkdir()
        (root / 'probes/surface.py').write_text("RUN_PURPOSE = 'probe'\nMODEL_POLICY = {'mode':'off'}\ncase.nexus.note('auxiliary observation only')\n")
        assert admission_check(root, 'probes/surface.py')['passed']
        (root / 'tests/REQ/C1.py').write_text(HEADER + "def run(case):\n    case.nexus.note('not a business assertion')\n")
        findings = admission_check(root, 'tests/REQ/C1.py')['findings']
        assert any(f['code'] == 'case_assertion_missing' for f in findings)
        (root / 'tests/REQ/C1.py').unlink()
        store = RecordStore(base / 'records')
        core, payload = record(store, 'debug', 'debug.py')
        core.executors = {'adb': Channel()}
        core._hierarchy_fields = lambda *args, **kwargs: (P.EventStatus.PASS, {'nodes': [], 'observation': {'truncated': False}})
        payload.workspace = str(root)
        stop = threading.Event(); errors = []
        def worker():
            try:
                debug_session.run(core, payload, store, stop)
            except BaseException as error:
                errors.append(error)
        previous = Path.cwd()
        thread = threading.Thread(target=worker, daemon=True); thread.start()
        try:
            wait_for(lambda: store.metadata(payload.task_id, payload.attempt_id), lambda m: m.get('debug_state') == 'ready')
            debug_commands.submit(store, payload.task_id, payload.attempt_id, {
                'client_request_id': 'probe-one', 'script_path': 'probes/surface.py'})
            result = wait_for(lambda: debug_commands.current(store, payload.task_id, payload.attempt_id, 'probe-one'),
                              lambda r: r and r['state'] == 'completed')['result']
            assert result['status'] == 'completed' and result['result_semantics'] == 'auxiliary_probe', result
            counts = result['execution_signals']
            assert counts['debug_completed'] == 1 and counts['assertions_judged'] == 0
            assert counts['formal_case_verdicts'] == 0 and not counts['source_mapping_present']
            assert result['formal_case_verdict'] is None
            # Recorded assertions in debug still cannot become formal verdicts.
            assert signals({'status': 'completed'}, [{'status': 'pass'}], source_mapping={'case_id': 'C1'}, evidence_count=1)['execution_signals']['formal_case_verdicts'] == 0
        finally:
            stop.set(); thread.join(timeout=10); os.chdir(previous)
        assert not thread.is_alive() and not errors, errors
    now = time.time()
    params = {'to_address': 'fixture@example.invalid', 'since_ts': now - 1, 'deadline_ts': now + 60,
              'max_wait_ms': 1000, 'poll_interval_ms': 200, 'subject_contains': 'OTP', 'from_allowlist': ['sender@example.invalid']}
    assert validate_otp(params, bound=True, now=now) == params
    invalid = [dict(params, list=True), dict(params, max_wait_ms=90001), dict(params, poll_interval_ms=0),
               dict(params, since_ts='yesterday'), dict(params, from_allowlist='sender'), dict(params, max_wait_ms=True)]
    for value in invalid:
        try:
            validate_otp(value, bound=True, now=now)
        except ValueError as error:
            assert 'fixture@example.invalid' not in str(error)
        else:
            raise AssertionError('Invalid OTP parameters accepted')
    req = SimpleNamespace(params=dict(params, search='unimplemented'), execution_contract_version=1,
                          timeout_sec=10, run_id='fixture', binding_id='')
    core = SimpleNamespace(node_id='fixture', _plugins_ready=True, _requests=SimpleNamespace(stopped=lambda _: False),
                           binding_guard=SimpleNamespace(validate=lambda _: None))
    def failure(event, started, summary, command, **kwargs):
        return SimpleNamespace(status='fail', summary=summary, raw_response={})
    with patch.object(service, '_fail', side_effect=failure), patch.object(service, '_event', return_value=None), \
         patch.object(service, 'plain_value', side_effect=AssertionError('Invalid arguments must not read mailbox config')):
        rejected = service._gmail(core, req, None, 'fixture')
        assert rejected.raw_response['operation_executed'] is False
        unsupported = service.handle_plugin_cap(core, req, 'plugin.gmail.search')
        assert unsupported.raw_response['reason_code'] == 'unsupported_capability'
        assert [c['id'] for c in unsupported.raw_response['capabilities']] == ['plugin.gmail.fetch_otp']
    req.params = params
    with patch.object(service, 'plain_value', return_value='fixture'), patch.object(service, 'secret_value', return_value='fixture-secret'), \
         patch.object(service, 'fetch_otp_via_imap', return_value='123456') as fetch, \
         patch.object(service, 'make_event_result', side_effect=lambda event, **kwargs: SimpleNamespace(**kwargs)):
        result = service._gmail(core, req, None, 'fixture')
        assert result.raw_response['source'] == 'gmail' and 'mail_body' not in result.raw_response
        assert fetch.call_args.kwargs['subject_contains'] == 'OTP'
        assert fetch.call_args.kwargs['from_allowlist'] == ['sender@example.invalid']
    with patch.object(state, '_item', return_value={}), patch.object(state, 'account_name', return_value='fixture-account'), \
         patch.object(state, 'has_secret', return_value=False), \
         patch.object(state, 'installed', return_value=True), patch.object(state, 'configured', return_value=True):
        gmail = next(p for p in state.status_list('fixture') if p['id'] == 'gmail')
        assert gmail['capabilities'] == gmail_capabilities()
    print('PASS: real disposable debug probe; source-less/no-assertion not formal completion; static assertion rejection; OTP filters forwarded; unsupported capability discoverable; invalid/unknown parameters rejected before config/IO; no mail-content claim')


if __name__ == '__main__':
    main()
