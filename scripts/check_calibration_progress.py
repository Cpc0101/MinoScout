#!/usr/bin/env python3
"""Offline authoring progress and candidate semantics; no device or network."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from check_authoring_boundaries import fixture, signal, rejects
from mino_scout.runtime import deterministic as D
from mino_scout.runtime.flow_progress import CaseFlow
from mino_scout.runtime.business_report import build_report
from mino_scout.runtime.investigation_progress import fingerprint


def main():
    case,app=fixture(authoring=True)
    case._observations['obs']={'valid':True,'app':'sample'}
    with patch.object(D,'read_condition',return_value=(False,{'observed':['Ready']},True)):
        result=D.verify(app,'text','READY')
        assert result.ok and result.status=='accepted' and not result.data['business_verified']
    report=build_report({'source_snapshot':{'expectations':[{'id':'E1','text':'READY'}]},'run_purpose':'authoring'},
                         {},[(1,'assertion/result',dict(case._assertions[0],source_ref='E1')),
                             (2,'assertion/result',case._assertions[0])])
    assert report['candidate_matches']==2 and report['counts']['pass']==0
    assert report['auxiliary_assertions']=={'total':1,'pass':0,'fail':0,'unknown':1}
    case,app=fixture(authoring=True);case._role='check'
    case._observations['obs']={'valid':True,'app':'sample'}
    with patch.object(D,'read_condition',return_value=(False,{'observed':['Ready']},True)):
        rejects('assertion_failed',lambda:D.verify(app,'text','READY'))
    # A negative assertion passes only when producer observation is sufficient.
    for sufficient in (True,False):
        case,app=fixture()
        case._observations['obs']={'valid':True,'app':'sample'}
        with patch.object(D,'read_condition',return_value=(False,{'matches':0},sufficient)):
            if sufficient: assert D.verify(app,'state','visible',control='project.delete',wanted=False).ok
            else: rejects('observation_insufficient',lambda:D.verify(app,'state','visible',control='project.delete',wanted=False))
    case,app=fixture(authoring=True)
    flow=CaseFlow(case,SimpleNamespace())
    value={'page':'create','role':'member','controls':['new'], 'expected_transition':False}
    assert flow.progress('entry',signal(case,value))['new_fact']
    assert flow.progress('entry',signal(case,dict(reversed(list(value.items())))))['remaining']==1
    rejects('investigation_no_progress',lambda:flow.progress('entry',signal(case,value)))
    case,app=fixture()
    rejects('locator_exploration_denied',lambda:CaseFlow(case,SimpleNamespace()).progress('entry',signal(case,value)))
    case,app=fixture(authoring=True); flow=CaseFlow(case,SimpleNamespace())
    first=signal(case,value);flow.progress('entry',first)
    try:flow.progress('entry',first)
    except ValueError as e:assert 'reused' in str(e)
    else:raise AssertionError('reused observation')
    case._debug_write_error=__import__('mino_scout.runtime.script_exec',fromlist=['ScriptAbort']).ScriptAbort('unknown',reason_code='write_outcome_unknown',status='blocked')
    rejects('write_outcome_unknown',lambda:flow.progress('entry',signal(case,value)))
    assert fingerprint(value)==fingerprint(dict(reversed(list(value.items()))))
    # The formal context comes from the same registered business readback and
    # earlier trigger, not from a free-standing calibration declaration.
    from mino_scout.runtime.verification_plan import bind_assertion
    context=dict(path_id='create',uncertainty='alias',app_id='app',platform='web',
                 environment='test',surface='domestic',build='b1',role='member',
                 tenant='A',locale='zh-CN',feature_flags_hash='f'*64,inputs_hash='a'*64)
    obj=dict(app_key='sample',control='result',field='value')
    trigger=dict(source_ref='S1',app_key='sample',capability='tap',control='project.new')
    case,app=fixture(contract=True)
    case._source_ref='E1';case._source_roles={'E1':'check'}
    case._execution_contract['verification_plan']={'items':[dict(id='E1',object=obj,triggers=[trigger],knowledge_refs=[])]}
    case._knowledge_mapping={'E1':[]}
    case._successful_actions=[dict(source_ref='S1',app='sample',capability='tap',control='project.new',serial=1,identity={})]
    observation=dict(object=obj,serial=2,identity={})
    proof=bind_assertion(case,'E1',observation,'equal',{'actual':{'calibration_scope':context}})
    assert proof['verification_binding']['calibration_scope']==context
    assert proof['verification_binding']['triggers'][0]['control']=='project.new'
    from mino_scout.runtime.obligation_receipts import project
    atoms=project({'E1':[dict(id='E1',text='result')]},
                  [dict(source_ref='E1',assertion_kind='business',status='pass',
                        obligation='E1',observation_id='obs',**proof)])
    assert atoms[0]['verification_binding']['calibration_scope']==context
    from mino_scout.runtime.investigation_progress import FragmentProgress
    case, app = fixture(authoring=True)
    case.app_id='app';case.env='test';case._sn='fixture-device'
    gate = FragmentProgress()
    for index in range(4):
        observation = signal(case, {'page':'create', 'node_ref':str(index)})
        record = case._result_observations[id(observation)]
        case._observations[record['observation_id']].update(serial=index+1,source_ref='S1')
        outcome = dict(status='completed',phase='completed',request_id=str(index),reason_code='')
        gate.consume(case,outcome,first_serial=index,assertions=[])
    assert outcome['reason_code'] == 'investigation_no_progress'
    from mino_scout.runtime.api_testing import CaseApi
    with patch('mino_scout.runtime.api_testing.httpx.Client') as transport:
        rejects('investigation_no_progress',lambda:CaseApi(case).request('POST','https://fixture.invalid/change'))
        transport.assert_not_called()
    fresh = signal(case, {'page':'created'})
    case._observations[case._result_observations[id(fresh)]['observation_id']].update(serial=5,source_ref='S1')
    outcome=dict(status='completed',phase='completed',request_id='fresh')
    assert gate.consume(case,outcome,first_serial=4,assertions=[])['streak'] == 0
    outcome=dict(status='blocked',phase='execute',request_id='unknown',execution_started='unknown',reason_code='write_outcome_unknown')
    assert gate.consume(case,outcome,first_serial=4,assertions=[]) is None
    assert outcome['reason_code'] == 'write_outcome_unknown'
    case._debug_write_error=__import__('mino_scout.runtime.script_exec',fromlist=['ScriptAbort']).ScriptAbort(
        'unknown write',reason_code='api_write_outcome_unknown',status='blocked')
    with patch('mino_scout.runtime.api_testing.httpx.Client') as transport:
        rejects('api_write_outcome_unknown',lambda:CaseApi(case).request('POST','https://fixture.invalid/change'))
        transport.assert_not_called()
    # Context binding keeps primitive business assertions unchanged and takes
    # role/tenant/locale/flags only from registered same-identity reads.
    from mino_scout.server_comm.protocol import execution_digest
    case, app=fixture(contract=True)
    case._tested_build='b1'
    case._execution_contract.update(target={k:context[k] for k in ('app_id','platform','environment','surface','build')},inputs_hash=execution_digest({}))
    flow=CaseFlow(case,SimpleNamespace())
    value=signal(case,'READY')
    role=signal(case,'member');tenant=signal(case,'A');locale=signal(case,'zh-CN');flags=signal(case,{})
    assert flow.calibration_context(value,path_id='create',uncertainty='alias',role=role,tenant=tenant,locale=locale,feature_flags=flags) is value
    native=case._observations[case._result_observations[id(value)]['observation_id']]
    assert native['calibration_scope']['feature_flags_hash']==execution_digest({})
    assert case._signal(value)[0]=='READY'
    other=signal(case,'admin',app='other')
    rejects('observation_value_mismatch',lambda:flow.calibration_context(value,path_id='create',uncertainty='alias',role=other,tenant=tenant,locale=locale,feature_flags=flags))
    from mino_scout.runtime.input_contract import runtime_input_capabilities
    from mino_scout.server_comm.protocol import supports_flow_feature
    capabilities = runtime_input_capabilities()
    assert all(supports_flow_feature(capabilities, name) for name in
               ('investigation_progress','automatic_fragment_progress','calibration_context'))
    import ast
    from mino_scout.runtime.sdk_discovery import namespace_findings
    assert not namespace_findings(ast.parse('def run(case):\n    case.flow.calibration_context(value, path_id="entry", uncertainty="alias", role=role, tenant=tenant, locale=locale, feature_flags=flags)'))
    assert namespace_findings(ast.parse('def run(case):\n    case.flow.imaginary()'))[0][1]=='sdk_method_unknown'
    from mino_scout.runtime.script_check import _CASE_ATTRS
    assert 'flow' in _CASE_ATTRS
    print('PASS: candidate != PASS, authoring checks strict, negative assertion completeness, fresh progress, formal denial, repeated-state stop, unknown-write preservation, automatic fragment stop/recovery, primitive context binding')

if __name__=='__main__':main()
