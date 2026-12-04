#!/usr/bin/env python3
"""Offline stage-boundary checks; no real account, device, or network access."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import ast
import json
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import patch_source
from mino_scout.runtime import deterministic as D, script_exec as R
from mino_scout.runtime.debug_session import check_workspace_version
from mino_scout.runtime.record_export import export_database
from mino_scout.runtime.script_validation import action_mapping_findings
from mino_scout.platform.web.playwright_locators import locator_from_params


def fixture(*, authoring=False, contract=False):
    case = object.__new__(R.Case)
    case.__dict__.update(
        _debug=authoring, _execution_contract={'contract': 'fixture'} if contract else {},
        _model_gate=SimpleNamespace(run_purpose='authoring' if authoring else 'regression',
            calls=0, elapsed_ms=0, by_rule={}, policy={'mode': 'off'}),
        _debug_write_error=None, _latched_error=None, _role='', _source_ref='', _step_id='', _step=None,
        _source_hash='', _source_snapshot={}, _source_context={}, _source_roles={}, _source_clauses={},
        _obligations={}, _obligation='', _obligations_covered=set(), _covered=set(), _knowledge_used=set(),
        _knowledge_mapping={}, _action_mapping={}, _recipe_results={}, _admission={}, _contract_hash='',
        _inconclusive_steps=[], _assertions=[], _observations={}, _result_observations={},
        _successful_actions=[], _active_identity={}, _accepted_differences=[], _recorder=None,
        _failure_role='', _failure_ref='', _failure_title='', _apps={}, _expected_build='', _platform='web',
        _case_body_started=False, deadline=0, stop=None, core=SimpleNamespace(), run_id='offline',
    )
    case.events = []
    case._callback = lambda capability, body, timeout: case.events.append(deepcopy(body)) or {}
    app = SimpleNamespace(case=case, key='sample', _platform='web', _observation_id='obs', _artifact_id='')
    app._guard = case._guard
    return case, app


def signal(case, value, *, known=True, valid=True, app='sample'):
    result = R.ActionResult(ok=True, summary='fixture', status='pass', data={'value':value,'known':known})
    ident = 'observation-' + str(len(case._result_observations))
    case._observations[ident] = {'valid':valid,'app':app,'object':{'app_key':app}}
    case._result_observations[id(result)] = {'result':result,'observation_id':ident,'app':app,
                                           'data':deepcopy(result.data),'object':{'app_key':app}}
    return result


def rejects(reason, call):
    try:
        call()
    except R.ScriptAbort as error:
        assert error.reason_code == reason, (reason, error.reason_code)
        return error
    raise AssertionError('Expected rejection: ' + reason)


def check_stages():
    case, app = fixture(authoring=True)
    assert case.authoring
    with R._Scope(case, 'Locate address', 'do', 'S1'):
        R._Nexus(case).inconclusive('Address entry unresolved', details={
            'expected_aliases':['Add a new address'], 'actual_candidates':[],
            'url':'https://fixture.invalid/checkout', 'screenshot':'fixture-artifact'})
    assert case.events[-1]['status'] == 'blocked' and case.events[-1]['reason_code'] == 'inconclusive'
    assert 'S1' not in case._covered and not case._latched_error
    D.verify_observation(app, signal(case, '12.00'), '12.00')
    outcome = R._report_outcome(case, {'status':'pass'})
    assert outcome['status'] == 'blocked' and outcome['reason_code'] == 'inconclusive'
    assert outcome['test_report']['inconclusive_steps'][0]['source_ref'] == 'S1'

    for authoring, contract in ((False, False), (True, True)):
        case, app = fixture(authoring=authoring, contract=contract)
        assert not case.authoring
        error = rejects('inconclusive', lambda: R._Nexus(case).inconclusive('missing entry'))
        assert case._latched_error is error
        rejects('inconclusive', lambda: R._validate_case(case, allow_observation_only=True))

    case, app = fixture(authoring=True)
    with R._Scope(case, 'Business check', 'check', 'E1'):
        error = rejects('assertion_downgrade_denied', lambda: R._Nexus(case).inconclusive('not checked'))
    assert case._latched_error is error and not case._inconclusive_steps

    case, app = fixture(authoring=True)
    with R._Scope(case, 'Probe then actual failure', 'do', 'S1'):
        R._Nexus(case).inconclusive('probe unavailable')
        rejects('assertion_failed', lambda: D.verify_observation(app, signal(case, 2), 3))
    assert case.events[-1]['status'] == 'fail' and case.events[-1]['reason_code'] == 'assertion_failed'
    rejects('assertion_failed', lambda: R._validate_case(case, allow_observation_only=True))

    case, app = fixture(authoring=True)
    case._debug_write_error = R.ScriptAbort('unknown write', reason_code='write_outcome_unknown', status='blocked')
    rejects('write_outcome_unknown', lambda: R._Nexus(case).inconclusive('continue'))
    assert not case._inconclusive_steps
    import threading
    for method in ('blocked', 'inconclusive'):
        case, app = fixture(authoring=True)
        case._debug_write_error = R.ScriptAbort('unknown write', reason_code='write_outcome_unknown', status='blocked')
        case.stop = threading.Event()
        case.stop.set()
        assert rejects('write_outcome_unknown', lambda: getattr(R._Nexus(case),method)('continue')) is case._debug_write_error
        assert not case._inconclusive_steps
    case, app = fixture(authoring=True)
    R._validate_case(case, allow_observation_only=True)
    case, app = fixture()
    rejects('assertion_missing', lambda: R._validate_case(case, allow_observation_only=True))
    for authoring in (False, True):
        case, app = fixture(authoring=authoring)
        error = rejects('locator_missing', lambda: R._Nexus(case).blocked(
            'frozen control missing; no click', reason_code='locator_missing'))
        # Catching blocked cannot enable subsequent writes or manufacture a pass.
        assert case._latched_error is error
        case._recipe_inspecting = False
        real_app = object.__new__(R.App)
        real_app._case, real_app.key, real_app._seq = case, 'sample', 0
        rejects('locator_missing', lambda: real_app._begin_action('launch_app', {}))
        rejects('locator_missing', lambda: R._validate_case(case, allow_observation_only=True))


def check_observations():
    for value, expected, operator in [('is-disabled selected','is-disabled','has_token'),
                                      ('Japan address','Japan','contains'),(2.5,3,'lte'),(2,1,'gte'),(2,3,'not_equal')]:
        case, app = fixture()
        D.verify_observation(app, signal(case,value),expected,operator=operator)
        assert case._assertions[-1]['actual'] == value
    for kwargs, reason in [({'known':False},'observation_insufficient'), ({'valid':False},'observation_stale'),
                            ({'app':'other'},'observation_value_mismatch')]:
        case, app = fixture()
        rejects(reason, lambda: D.verify_observation(app, signal(case,1,**kwargs),1))
        assert not case._assertions
    case, app = fixture()
    rejects('observation_required', lambda: D.verify_observation(app,
        R.ActionResult(ok=True,summary='invented',status='pass',data={'value':1,'known':True}),1))
    value = signal(case,1)
    value.data['value'] = 2
    D.verify_observation(app,value,1)
    assert case._assertions[-1]['actual'] == 1
    case, app = fixture()
    rejects('assertion_failed', lambda: D.verify_observation(app,signal(case,'not-is-disabled'),'is-disabled',operator='has_token'))
    for expected in (True, float('nan'), '3'):
        case, app = fixture()
        rejects('assertion_invalid', lambda: D.verify_observation(app,signal(case,2),expected,operator='lte'))
    case, app = fixture()
    rejects('assertion_failed', lambda: D.verify_observation(app,signal(case,True),1))

    case, app = fixture()
    app._control_cell = lambda control: {'selector':{'kind':'role','value':'button','name_regex':'Add .*address'}}
    rejects('locator_exploration_denied', lambda: D.control_selector(app,'checkout.add'))
    # Action resolution rejects exploratory selectors before contacting a device.
    real_app = object.__new__(R.App)
    real_app._case, real_app.key = case, 'sample'
    rejects('locator_exploration_denied', lambda: real_app._cell_params(app._control_cell('x'), app._control_cell('x')['selector'], None))
    for selector in ({'kind':'text','value':'Save'}, {'kind':'css','value':'#save'},
                     {'kind':'role','value':'button','name':'Save'}):
        params = real_app._cell_params({'selector':selector}, selector)
        assert params['require_unique'] is True
    case, app = fixture(authoring=True)
    app._control_cell = lambda control: {'selector':{'kind':'role','value':'button','name_regex':'Add .*address'}}
    assert D.control_selector(app,'checkout.add')['name_regex']

    # The only synthetic observation is supplied by this disposable fixture.
    from unittest.mock import patch
    for authoring in (True, False):
        case, app = fixture(authoring=authoring)
        case._observations['obs'] = {'valid':True,'app':'sample'}
        with patch.object(D,'read_condition',return_value=(False,{'observed':['Ready']},True)):
            if authoring:
                D.verify(app,'text','READY',strict=False)
                assert case._assertions[-1]['status'] == 'accepted'
            else:
                rejects('assertion_failed', lambda: D.verify(app,'text','READY',strict=False))



def check_extended_observations():
    values = [("日本 美国", ["日本","美国"], "contains_all"),
              ("金额必填", ["必填","格式错误"], "contains_any"),
              ("JPY 120", "$", "not_contains"), ("三字值",3,"length_lte"),
              ("已选 1 个国家/地区",1,"selected_count"),
              ("上次更新 2026-12-02", "date_present","format"),
              ("1 单位美元 = 120 日元","usd_conversion_formula","format"),
              (["120","1"],["120","1"],"equal")]
    for actual, expected, operator in values:
        case, app = fixture()
        D.verify_observation(app, signal(case,actual), expected, operator=operator)
        assert case._assertions[-1]['status'] == 'pass'
    for actual,expected,operator,reason in [
        ("日本",[],"contains_all","assertion_invalid"),
        ("文本",[""],"contains_any","assertion_invalid"),
        ("已选 1 个，已选 2 个",1,"selected_count","observation_insufficient"),
        ("2026-12-02","(a+)+$","format","assertion_invalid"),
        ("无日期","date_present","format","assertion_failed")]:
        case, app = fixture()
        rejects(reason,lambda:D.verify_observation(app,signal(case,actual),expected,operator=operator))
    from unittest.mock import patch
    for observation,known in [({'count':0,'nodes':[],'complete':True},True),
                              ({'count':101,'nodes':[],'complete':False},False),
                              ({'count':1,'nodes':[{'value':None}],'complete':True},False),
                              ({'count':1,'nodes':[{'value':'120','sensitive':True}],'complete':True},False)]:
        case, app = fixture()
        app._control_cell = lambda control: {'selector':{'kind':'css','value':'input'}}
        with patch('mino_scout.platform.web.script.observe_control',return_value=observation):
            _,_,actual_known = D.read_condition(app,'values','','fixture',False,None)
        assert actual_known is known
    from mino_scout.platform.web.playwright_locators import exact_visible_pattern
    assert exact_visible_pattern('Order now').fullmatch('Order now\u200c\u200d')
    assert not exact_visible_pattern('Order now').fullmatch('Order now later')


def check_roles():
    class Locator:
        def count(self): return 2
    class Page:
        def get_by_role(self,role,**kwargs):
            assert role == 'button' and kwargs['name'].search('Add a new address')
            return Locator()
    rejects('locator_ambiguous', lambda: locator_from_params(Page(),
        {'role':'button','role_name_regex':'Add a new .*address','require_unique':True}))
    class ExactPage:
        def get_by_text(self, pattern):
            assert pattern.fullmatch('Save') and not pattern.fullmatch('Save later')
            return Locator()
        def get_by_role(self, *args, **kwargs):
            raise AssertionError('formal text must not fall back to other roles')
    rejects('locator_ambiguous', lambda: locator_from_params(ExactPage(),
        {'selector_text':'Save','require_unique':True}))


def check_snapshots(root):
    current = 'b'*64
    error = rejects('workspace_version_conflict',lambda: check_workspace_version('a'*64,current))
    assert error.details['current_workspace_hash'] == current
    assert error.details['execution_started'] == 'no' and current in str(error)
    check_workspace_version(current,current)
    records = root/'records'; folder = records/'fixture'; folder.mkdir(parents=True)
    source = folder/'records.sqlite3'
    with sqlite3.connect(source) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE attempts(id TEXT)')
        db.commit()
        db.execute("INSERT INTO attempts VALUES('committed')"); db.commit()
        before = source.read_bytes()
        db.execute("INSERT INTO attempts VALUES('uncommitted')")
        result = export_database(records,'fixture',root/'snapshot.sqlite3')
        assert result['attempts'] == 1 and source.read_bytes() == before
        with sqlite3.connect(result['output']) as snapshot:
            assert snapshot.execute('SELECT id FROM attempts').fetchall() == [('committed',)]
        try: export_database(records,'fixture',root/'snapshot.sqlite3')
        except FileExistsError: pass
        else: raise AssertionError('Existing snapshot overwritten')
        db.rollback()
    bad = ast.parse("CASE_ACTIONS={'S2':['tap']}\ndef run(case):\n    with case.nexus.do('tap', source_ref='S1'):\n        pass\n")
    assert action_mapping_findings(bad)[0][1] == 'action_mapping_invalid'


def check_formal_authoring_rejected(root):
    from unittest.mock import patch
    import threading
    import time
    from hardening_fixture import prepare, record, SOURCE, HEADER
    from mino_scout.runtime import script_source
    from mino_scout.runtime.records import RecordStore
    repo = root / 'repo'; prepare(repo)
    core, payload, channel = record(RecordStore(root / 'records'), repo,
                                  header=HEADER.replace("RUN_PURPOSE = 'regression'", "RUN_PURPOSE = 'authoring'"))
    with patch_source(return_value={'complete':True,'sheet_id':'offline',
                     'table':[[SOURCE[key] for key in ('case_id','preconditions','steps','expectations')]]}):
        outcome = R.run(core, payload, repo, deadline=time.monotonic()+10, stop=threading.Event())
    assert outcome['status'] == 'blocked' and outcome['reason_code'] == 'authoring_requires_debug'
    assert outcome['execution_started'] == 'no' and not channel.writes and not outcome.get('case_body_started', False)


def main():
    check_stages(); check_observations(); check_extended_observations(); check_roles()
    with tempfile.TemporaryDirectory(prefix='mino-authoring-boundary-') as folder:
        check_snapshots(Path(folder))
        check_formal_authoring_rejected(Path(folder) / "formal")
    print(json.dumps({'scope':'offline, synthetic observations, no devices/network',
        'checks':['authoring-only exploration','no false PASS','check/unknown-write preservation',
                  'formal observation-only rejection','fresh registered typed comparisons',
                  'formal single-selector boundary','formal strict text','role uniqueness',
                  'stale hash recovery receipt','committed WAL-only export','action mapping',
                  'typed collection/null/truncation handling','fixed-format comparisons','zero-width exact CTA'],
        'result':'passed'},ensure_ascii=False,indent=2))

if __name__ == '__main__': main()
