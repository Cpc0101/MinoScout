#!/usr/bin/env python3
"""Execution contract regressions in disposable records, with synthetic device facts."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import SOURCE, HEADER, PREFIX, GOOD, prepare, record
from mino_scout.runtime import script_exec as R, script_source
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.case_dependencies import dependency_snapshot, admission_check
from mino_scout.runtime.workspaces import source_snapshot
from mino_scout.server_comm import protocol as P


def main():
    results=[]
    fixtures=[]
    with tempfile.TemporaryDirectory(prefix='mino-hardening-') as folder:
        base=Path(folder); root=base/'repo'; prepare(root)
        os.environ['MINO_SCOUT_DEV_HOME']=str(base/'scout')
        store=RecordStore(base/'records')
        def execute(label, body=GOOD, expected='pass', reason='', source=SOURCE, live=None, header=HEADER, **kwargs):
            core,payload,channel=record(store,root,source,body=body,header=header,**kwargs)
            raw=live or source
            with patch.object(script_source,'read_sheets',return_value={'complete':True,'sheet_id':'offline', 'table':[[raw[k] for k in ('case_id','preconditions','steps','expectations')]]}):
                outcome=R.run(core,payload,root,deadline=time.monotonic()+10,stop=threading.Event())
            assert outcome['status']==expected and (not reason or outcome.get('reason_code')==reason), (label,outcome)
            summary=store.finish(payload.task_id,payload.attempt_id,outcome)
            if expected=='pass':
                assert summary['execution_evidence']['admission']['passed'] is True
                assert summary['execution_evidence']['obligations']['missing']==[]
                assert summary['test_report']['items'][0]['observation_id']
                assert summary['test_report']['context']['contract_hash']==P.execution_digest(payload.execution_contract)
            if label in {'legitimate observed assertion and action', 'genuine assertion failure'}:
                fixtures.append({'payload':P.dump_script_run(payload), 'summary':summary})
            results.append({'scenario':label,'status':'passed','observed_status':expected,'reason':outcome.get('reason_code','')})
            return core,payload,channel,summary
        execute('legitimate observed assertion and action')
        execute('genuine assertion failure',PREFIX + GOOD[len(PREFIX):].replace("text='READY'), True)", "text='READY'), False)"),sn='offline-phone-2',expected='fail',reason='assertion_failed')
        execute('empty contract',contract=False,expected='blocked',reason='execution_contract_required')
        bad=PREFIX+"    with case.nexus.check('Fake actual', source_ref='E1'):\n        actual = True\n        case.nexus.assert_equal(actual, True)\n"
        execute('variable-made actual rejected',bad,expected='blocked',reason='observation_required')
        execute('constant assertion static gate',bad.replace('actual, True','True, True'),expected='blocked',reason='script_admission_failed')
        execute('empty source step',GOOD.replace('        app.launch()','        pass'),expected='blocked',reason='action_coverage_missing')
        execute('missing action mapping',header=HEADER.replace("CASE_ACTIONS = {'S1': ['launch_app']}\n",''),expected='blocked',reason='action_mapping_missing')
        changed={**SOURCE,'expectations':'E1: Different expected behavior'}
        execute('source drift',live=changed,expected='blocked',reason='source_text_mismatch')
        compound={**SOURCE,'expectations':'E1: READY is displayed and no old overlay'}
        execute('compound assertion requires atom',source=compound,expected='blocked',reason='obligation_required')
        compound_body=PREFIX+"    with case.nexus.check('Read readiness', source_ref='E1', obligation='E1.1'):\n        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)\n"
        execute('missing compound atom',compound_body,source=compound,expected='blocked',reason='source_coverage_missing')
        execute('all compound atoms',compound_body+"    with case.nexus.check('No old overlay', source_ref='E1', obligation='E1.2'):\n        case.nexus.assert_equal(app.observe(field='text_present', text='OLD'), False)\n",source=compound)
        mem={'revision_id':'reviewed-correction','status':'approved','kind':'correction','content':'Read the real hover state','content_hash':P.execution_digest({'status':'approved','kind':'correction','content':'Read the real hover state'})}
        execute('required memory mapping',memories=[mem],expected='blocked',reason='knowledge_mapping_missing')
        execute('required memory applied',header=HEADER+"CASE_KNOWLEDGE = {'E1': ['reviewed-correction']}\n",memories=[mem])
        _,_,channel,_=execute('wrong build before business write',build='2.0',expected='blocked',reason='tested_build_mismatch')
        assert not channel.writes
        execute('correct build',build='1.0')
        # Stale and mutated signal facts are tested through actual Case instances.
        core,payload,_=record(store,root)
        with patch.object(script_source,'read_sheets',return_value={'complete':True,'table':[['C1',SOURCE['preconditions'],SOURCE['steps'],SOURCE['expectations']]]}):
            case=R.Case(core,payload,root,deadline=0,stop=threading.Event())
        app=case.init(case.config.sample); signal=app.observe(field='text_present',text='READY'); signal.data['value']=False
        case.nexus.assert_equal(signal,True)
        app.launch()
        try: case.nexus.assert_equal(signal,True)
        except R.ScriptAbort as exc: assert exc.reason_code=='observation_stale'
        else: raise AssertionError('stale observation accepted')
        results.append({'scenario':'mutation ignored and stale observations rejected','status':'passed'})
        # Registered network/focused receipts cannot be replaced by mutable or made-up fields.
        result=R.ActionResult(ok=True,status='pass',summary='Synthetic observation',data={'receipt':{'status':200}})
        case._report('network_expect_wait',result,'synthetic',1,app=app.key)
        result.data['receipt']['status']=500
        network=case.nexus.observed(result,'receipt.status')
        app.launch()
        case.nexus.assert_equal(network,200)
        for path in ('missing','receipt.no_status'):
            try:case.nexus.observed(result,path)
            except R.ScriptAbort as exc:assert exc.reason_code=='fact_unavailable'
            else:raise AssertionError('absent network field accepted')
        try:case.nexus.assert_equal(500,200,observation=network)
        except R.ScriptAbort as exc:assert exc.reason_code=='observation_value_mismatch'
        else:raise AssertionError('invented actual bound to real receipt')
        unknown=R.ActionResult(ok=True,status='pass',summary='Synthetic observation',data={'value':None,'known':False})
        case._report('read_focused',unknown,'synthetic',1,app=app.key)
        try:case.nexus.assert_equal(unknown,None)
        except R.ScriptAbort as exc:assert exc.reason_code=='observation_insufficient'
        else:raise AssertionError('unknown focused fact passed')
        results.append({'scenario':'network receipts frozen, missing/unknown facts and invented actual rejected','status':'passed'})
        (root/'tests/REQ/C1.py').write_text('from mino_scout.runtime.business_state import Phase, Signal, wait_phase\n'+HEADER+GOOD)
        assert admission_check(root,'tests/REQ/C1.py')['passed'] is True
        (root/'tests/REQ/C1.py').write_text('from mino_scout.runtime.script_exec import Case\n'+HEADER+GOOD)
        assert admission_check(root,'tests/REQ/C1.py')['passed'] is False
        results.append({'scenario':'documented public observations allowed; private Scout imports rejected','status':'passed'})
        # Symbol-sensitive matching and strict formatting stay deterministic.
        from mino_scout.runtime import deterministic as D
        assert D.loose_text('-10%',['+10%'])=='' and D.loose_text('$25.99',['$2599'])==''
        app._case._latched_error=None
        for wanted,actual,strict in [('-10%','+10%',True),('$25.99','$2599',True),('Foo Bar','foobar',True)]:
            with patch.object(D,'read_condition',return_value=(False,{'observed':[actual]},True)):
                # Use a fresh actual observation id, not a hand-made successful assertion.
                app.hierarchy()
                try: D.verify(app,'text',wanted,strict=strict)
                except R.ScriptAbort as exc: assert exc.reason_code=='assertion_failed'
                else: raise AssertionError('strict comparison accepted')
                app._case._latched_error=None
        results.append({'scenario':'strict format and significant price/discount symbols','status':'passed'})
        from mino_scout.runtime.debug_checkpoints import save, progress
        from mino_scout.runtime import debug_commands as commands
        # Checkpoint staleness is measured against reachable imports, not unrelated cases.
        (root/'flows').mkdir(); (root/'flows/__init__.py').write_text(''); (root/'flows/shared.py').write_text('VALUE = 1\n')
        (root/'模型.json').write_text('{}')
        (root/'tests/REQ/C1.py').write_text('from flows.shared import VALUE\n'+HEADER+GOOD)
        files,hashes,global_hash=source_snapshot(root); _,deps,dep_hash=dependency_snapshot(files,'tests/REQ/C1.py')
        assert dep_hash == P.execution_digest(deps)
        ident='debug-fixture';store.create(ident,ident,{'execution_kind':'debug','workspace':str(root)},ident);store.start(ident,ident)
        command={'script_path':'tests/REQ/C1.py','stage':'implemented','request_id':'checkpoint','evidence_request_id':''}
        result=save(store,ident,ident,command,files,hashes,global_hash,base)
        assert result['status']=='completed',result
        commands.submit(store,ident,ident,{'client_request_id':'checkpoint','kind':'checkpoint','script_path':command['script_path'],'stage':'implemented'})
        commands.take(store,ident,ident); commands.finish(store,ident,ident,'checkpoint',result)
        (root/'tests/REQ/B.py').write_text('invalid unrelated python!')
        assert admission_check(root,'tests/REQ/C1.py')['passed'] is True
        assert progress(store,ident,ident)['stale']==0
        (root/'flows/shared.py').write_text('VALUE = 2\n')
        assert progress(store,ident,ident)['stale']==1
        results.append({'scenario':'independent case does not stale checkpoint; shared dependency does','status':'passed'})
        # A real local git branch move cannot change the fixed execution commit.
        gitroot=base/'git';gitroot.mkdir()
        def git(*args): return subprocess.check_output(['git',*args],cwd=gitroot,stderr=subprocess.DEVNULL).decode().strip()
        git('init','-b','main');git('config','user.name','Fixture');git('config','user.email','fixture@example.invalid')
        (gitroot/'A.py').write_text('A=1\n');git('add','.');git('commit','-m','one');sha=git('rev-parse','HEAD')
        from mino_scout.runtime import script_repo
        assert script_repo.resolve_revision(str(gitroot),'main')==sha
        (gitroot/'A.py').write_text('A=2\n');git('commit','-am','two')
        checkout,actual=script_repo.checkout(str(gitroot),'main',sha,destination=base/'checkout')
        assert actual==sha and (checkout/'A.py').read_text()=='A=1\n'
        results.append({'scenario':'branch move retains fixed SHA','status':'passed'})
    if os.environ.get('MINO_HARDENING_FIXTURE'):
        Path(os.environ['MINO_HARDENING_FIXTURE']).write_text(json.dumps(fixtures,ensure_ascii=False,indent=2))
    print(json.dumps({'scope':'offline contracts, fake channels, temporary records and local Git only','checks':results},ensure_ascii=False,indent=2))


if __name__=='__main__': main()
