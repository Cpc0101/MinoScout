#!/usr/bin/env python3
"""Disposable record/phase/cache contracts; no business task or target UI."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def rejected(fn, code):
    try:
        fn()
    except Exception as exc:
        assert getattr(exc, 'reason_code', str(exc)) == code, repr(exc)
    else:
        raise AssertionError(code)


def main():
    with tempfile.TemporaryDirectory(prefix='mino-flow-check-') as temp:
        root = Path(temp)
        os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'home')
        from mino_scout.runtime.input_contract import runtime_input_capabilities
        from mino_scout.server_comm.protocol import supports_flow_feature
        announced = runtime_input_capabilities()
        for feature in ('phase_budgets', 'debug.wait', 'record.wait', 'record.network'):
            assert supports_flow_feature(announced, feature)
        from mino_scout.runtime.records import RecordStore, Recorder
        from mino_scout.runtime.flow_progress import CaseFlow
        from mino_scout.runtime.network_records import request_data, query, safe_url, curl
        from mino_scout.runtime.workspaces import source_snapshot
        store = RecordStore(root / 'records')
        def make(task, attempt, inputs=None, context=None):
            meta = dict(owner_user_id='owner', session_id=attempt, case_id='case', node_id='node', sn='web', platform='web')
            store.create(task, attempt, meta, attempt); store.start(task, attempt)
            case = SimpleNamespace(_recorder=Recorder(store, task, attempt), _recipe_owner='owner', app_id='app',
                env='pre', _platform='web', _sn='web', _hint={'env':'pre'}, _accounts_by_slot={}, _source_hash='source',
                _script_path='case.py', _flow_version='fixedcommit', _case_id='case', _task_id=task, session_id=attempt,
                _source_context=context or {}, _latched_error=None, _debug_write_error=None, deadline=time.monotonic()+30)
            def guard():
                if case._latched_error or case._debug_write_error:
                    raise case._latched_error or case._debug_write_error
            case._guard = guard
            case._signal = lambda signal: (signal.value, {'observation_id':signal.id})
            def equal(signal, expected, message):
                assert signal.value == expected
                case._recorder.append('assertion/result', {'status':'pass'})
            case.expect = SimpleNamespace(assert_equal=equal)
            case.flow = CaseFlow(case, SimpleNamespace(inputs=inputs or {}, phase_budgets={'generate':5}))
            return case
        from mino_scout.runtime.script_exec import Case, ScriptAbort
        expired=SimpleNamespace(flow=SimpleNamespace(deadline=time.monotonic()-1,active='generate'))
        rejected(lambda: Case._guard(expired), 'phase_timeout')
        expired._debug_write_error=ScriptAbort('unknown',reason_code='write_outcome_unknown',status='blocked')
        rejected(lambda: Case._guard(expired), 'write_outcome_unknown')
        signal = SimpleNamespace(value=True, id='fresh')
        case = make('task', 'a', {'asset_type':'human'})
        case.flow.validate_inputs({'type':'object','required':['asset_type']})
        with case.flow.phase('generate') as phase:
            phase.complete(outputs={'generation_id':'g1'}, evidence=signal)
            rejected(lambda: phase.complete(evidence=signal), 'phase_already_completed_or_inactive')
        summary = store.status('task','a')
        assert summary['status']=='running' and summary['assertions']['total']==0
        assert summary['phases'][0]['state']=='completed'
        version = summary['summary_version']
        wait = store.wait('task','a',after_version=version,timeout_sec=0.01)
        assert wait['wait_timed_out'] and not store.status('task','a')['cancel_requested']
        rejected(lambda: store.wait('task','a',after_version=version+1), 'record_wait_cursor_ahead')
        thread = threading.Thread(target=lambda: (time.sleep(.1), case._recorder.append('note',{'text':'progress'})))
        thread.start()
        assert store.wait('task','a',after_version=version,timeout_sec=1)['changed']; thread.join()
        store._finish('task','a',{'status':'blocked','execution_stopped':True,'browser_closed':True})
        resumed = make('resume','b', {'asset_type':'human'}, {'parent_task_id':'task','purpose':'resume'})
        with resumed.flow.phase('generate') as phase:
            assert phase.previous['outputs']['generation_id']=='g1'
            assert phase.reconcile(lambda outputs: signal, expected=True)['generation_id']=='g1'
        assert store.status('resume','b')['assertions']['total']==1
        changed = make('different','c', {'asset_type':'pet'}, {'parent_task_id':'task','purpose':'resume'})
        with changed.flow.phase('generate') as phase: assert phase.previous is None
        changed_variant=make('variant','variant', {'asset_type':'human'}, {'parent_task_id':'task','purpose':'resume'})
        changed_variant.flow.variant_id='other-row'
        with changed_variant.flow.phase('generate') as phase: assert phase.previous is None
        rejected(lambda: changed.flow.validate_inputs({'$ref':'https://example.invalid/schema'}), 'input_schema_external_reference')
        invalid = make('input','d')
        rejected(lambda: invalid.flow.validate_inputs({'required':['asset']}), 'input_precondition_failed')
        from mino_scout.runtime import debug_commands
        store.create('debug','dbg',dict(execution_kind='debug',owner_user_id='owner'),'dbg')
        store.start('debug','dbg')
        debug_commands.submit(store,'debug','dbg',{'client_request_id':'old','code':'pass'})
        debug_commands.take(store,'debug','dbg')
        debug_commands.finish(store,'debug','dbg','old',{'status':'pass'})
        debug_commands.submit(store,'debug','dbg',{'client_request_id':'active','code':'pass'})
        debug_commands.take(store,'debug','dbg')
        v=store.status('debug','dbg')['summary_version']
        historic=store.wait('debug','dbg',after_version=v,timeout_sec=1,request_id='old')
        assert historic['command']['request_id']=='old' and historic['active_command']['request_id']=='active'
        assert not historic['wait_timed_out'] and not historic['changed']
        isolated=make('isolated','iso', {'asset_type':'human'})
        with isolated.flow.phase('generate') as phase:
            phase.complete(outputs={'generation_id':'unknown'},evidence=signal)
        store._finish('isolated','iso',{'status':'blocked','resource_isolated':True,'execution_started':'unknown'})
        retry=make('isolated-resume','iso2', {'asset_type':'human'}, {'parent_task_id':'isolated','purpose':'resume'})
        with retry.flow.phase('generate') as phase: assert phase.previous is None
        assert case.flow.probe(lambda: case._recipe_inspecting) is True
        assert case._recipe_inspecting is False
        # Concurrent workers share only the observed blocker, never a successful probe.
        workers = [make('shared', 'w'+str(i)) for i in range(4)]
        calls, failures, lock = [], [], threading.Lock()
        def probe():
            with lock: calls.append(1)
            time.sleep(.1)
            return SimpleNamespace(value=False, id='blocked_observation')
        def work(c):
            try: c.flow.require('payment_mode',probe,shared=True)
            except Exception as exc: failures.append(exc.reason_code)
        threads=[threading.Thread(target=work,args=(c,)) for c in workers]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        assert len(calls)==1 and len(failures)==4
        assert failures.count('environment_precondition_failed')==1
        assert failures.count('shared_precondition_blocked')==3
        net = make('network','n')
        data=request_data(SimpleNamespace(method='POST',url='https://u:p@host/x?token=private&a=2',headers={'Authorization':'Bearer private','Content-Type':'application/json'},post_data='{"card_number":"4111","count":1}'))
        net._recorder.append('network/request',{**data,'request_id':'req','phase':'pay'})
        net._recorder.append('network/response',{'request_id':'req','status_code':429,'retry_after':'2'})
        result=query(store,'network','n',method='POST',status_code=429,phase='pay')
        encoded=json.dumps(result)
        assert 'private' not in encoded and '4111' not in encoded and 'Bearer' not in result['items'][0]['curl']
        assert result['items'][0]['retry_after']=='2' and result['read_only']
        assert not query(store,'network','n',after_seq=result['next_seq'])['items']
        form=request_data(SimpleNamespace(method='POST',url='https://host/',headers={},post_data='password=hidden'))
        assert form['body_omitted'] and curl(form) is None
        assert safe_url('https://[::1]:443/path')=='https://[::1]:443/path'
        assert safe_url('https://host:bad/')=='[UNAVAILABLE_URL]'
        workspace=root/'workspace'; workspace.mkdir(); path=workspace/'case.py'; path.write_text('one')
        original=source_snapshot(workspace)
        raw_read = Path.read_bytes
        with patch.object(Path, 'read_bytes', autospec=True, side_effect=raw_read) as reads:
            assert source_snapshot(workspace)==original
            assert reads.call_count == (1 if os.name == 'nt' else 0)
        stat=path.stat(); path.write_text('two-longer'); os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
        assert source_snapshot(workspace)[2]!=original[2]
        (workspace/'outputs').mkdir(); (workspace/'outputs'/'generated.json').write_text('{}')
        assert 'outputs/generated.json' not in source_snapshot(workspace)[0]
        print('PASS: phase evidence != verdict; fresh resume; input/scope isolation; serialized shared blocker; wait no cancel; redacted network export; content-cache invalidation')

if __name__=='__main__': main()
