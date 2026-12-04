"""Disposable Scout integration: frozen objects and resumable recipes; no business target."""
from copy import deepcopy
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import patch_source
from hardening_fixture import SOURCE, HEADER, GOOD, record, prepare
from mino_scout.runtime import script_exec as R, script_source
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.preparation import RecipeRead
from mino_scout.runtime.storage_scope import binding
from mino_scout.server_comm.protocol import execution_digest as digest


def main():
    with tempfile.TemporaryDirectory(prefix='mino-code-completion-') as tmp, binding('https://example.invalid', 'fixture'):
        os.environ['MINO_SCOUT_DEV_HOME'] = tmp + '/scout'
        root = Path(tmp) / 'repo'; prepare(root)
        store = RecordStore(Path(tmp) / 'records')
        text = {'complete': True, 'table': [[SOURCE[k] for k in ('case_id', 'preconditions', 'steps', 'expectations')]]}
        plan = {'review_ref': 'offline-reviewed-source', 'items': [{'id':'E1','source_ref':'E1','text':'READY is displayed',
            'object':{'app_key':'sample','control':'','field':'text_present','text':'READY'},
            'triggers':[{'source_ref':'S1','app_key':'sample','capability':'launch_app','control':''}], 'knowledge_refs':[]}]}
        for scenario in ('correct','wrong_object','missing_trigger','wrong_trigger_control','memory_on_prep','memory_on_assertion'):
            m = {'revision_id':'rule1','status':'approved','kind':'correction','content':'Read actual READY'}
            m['content_hash'] = digest({k:v for k,v in m.items() if k != 'revision_id'})
            memories = [m] if scenario.startswith('memory_') else []
            header = HEADER + ("CASE_KNOWLEDGE = {'" + ('P1' if scenario == 'memory_on_prep' else 'E1') + "':['rule1']}\n" if memories else '')
            core, payload, _ = record(store, root, header=header, memories=memories)
            payload.execution_contract['verification_plan'] = deepcopy(plan)
            if memories: payload.execution_contract['verification_plan']['items'][0]['knowledge_refs'] = ['rule1']
            if scenario == 'wrong_object': payload.execution_contract['verification_plan']['items'][0]['object']['field'] = 'value'
            if scenario == 'wrong_trigger_control': payload.execution_contract['verification_plan']['items'][0]['triggers'][0]['control'] = 'page.wrong'
            if scenario == 'missing_trigger': payload.execution_contract['verification_plan']['items'][0]['triggers'][0]['capability'] = 'hover_element'
            with patch_source(return_value=text):
                result = R.run(core, payload, root, deadline=time.monotonic()+10,stop=threading.Event())
            if scenario in {'correct','memory_on_assertion'}:
                assert result['status'] == 'pass', (scenario,result)
                assert result['execution_evidence']['obligation_results'][0]['verification_binding']['object'] == plan['items'][0]['object']
            else:
                assert result['status'] == 'blocked', (scenario,result)
                assert result['reason_code'] == {'wrong_object':'verification_object_mismatch','missing_trigger':'verification_trigger_missing','wrong_trigger_control':'verification_trigger_missing','memory_on_prep':'knowledge_assertion_mapping_missing'}[scenario],result
            print('PASS:',scenario)
        # Real loopback HTTP responses and real Scout response registration; no fabricated signals.
        state = {'phase':'absent','job':'job99','original':'old','submits':0,'resumes':0,'cleanups':0}
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers()
                self.wfile.write(json.dumps(state).encode())
            def do_POST(self):
                if self.path == '/prepare':state.update(phase='ready',submits=state['submits']+1)
                else:state.update(phase='complete',resumes=state['resumes']+1)
                self.do_GET()
            def do_DELETE(self):
                state.update(phase='clean',cleanups=state['cleanups']+1);self.do_GET()
            def log_message(self,*_):pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread = threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        url=f'http://127.0.0.1:{server.server_port}'
        def make_case():
            core,payload,_=record(store,root)
            with patch_source(return_value=text):
                case = R.Case(core,payload,root,deadline=time.monotonic()+30,stop=threading.Event())
                case._accounts_by_slot['fixture'] = SimpleNamespace(id='account1')
                return case
        case=make_case()
        def inspect(cp):
            response=case.api.get(url+'/state')
            return RecipeRead(response.observed('phase'),response.observed('job'),{'original':response.observed('original')})
        def crash(cp):
            case.api.post(url+'/prepare');raise RuntimeError('synthetic lost acknowledgement')
        try:case.preparation.run('prepare1',version='v1',account_ref='account1',inspect=inspect,prepare=crash)
        except RuntimeError:pass
        else:raise AssertionError('lost acknowledgement was ignored')
        case=make_case()
        ready=case.preparation.run('prepare1',version='v1',account_ref='account1',inspect=inspect,
            prepare=crash,resume=lambda cp:case.api.post(url+'/resume'))
        assert ready['status']=='complete' and ready['snapshot']=={'original':'old'} and ready['job_id']=='job99'
        assert state['submits']==1 and state['resumes']==1
        again=case.preparation.run('prepare1',version='v1',account_ref='account1',inspect=inspect,
            prepare=crash,resume=lambda cp:case.api.post(url+'/resume'))
        assert state['submits']==1 and state['resumes']==1 and again['status']=='complete'
        # Scheduled resume binds original node/account/task/attempt/job, even in a new run.
        origin = {'task_id':ready['original_task_id'],'attempt_id':ready['original_attempt_id'],'node_id':'offline','job_id':'job99','account_ref':'account1'}
        core,payload,_=record(store,root)
        payload.execution_contract['resume_origin']=origin
        with patch_source(return_value=text):
            case=R.Case(core,payload,root,deadline=time.monotonic()+30,stop=threading.Event())
        case._accounts_by_slot['fixture']=SimpleNamespace(id='account1')
        case.preparation.run('prepare1',version='v1',account_ref='account1',inspect=inspect,prepare=crash)
        try:case.preparation.run('missing-checkpoint',version='v1',account_ref='account1',inspect=inspect,prepare=crash)
        except ValueError as exc:assert str(exc)=='recipe_original_checkpoint_required'
        else:raise AssertionError('missing checkpoint restarted preparation')
        assert state['submits']==1
        core.node_id='other-node'
        with patch_source(return_value=text):
            try:R.Case(core,payload,root,deadline=0,stop=threading.Event())
            except R.ScriptAbort as exc:assert exc.reason_code=='resume_origin_node_mismatch'
            else:raise AssertionError('another node resumed local checkpoint')
        core.node_id='offline'
        cleaned=case.preparation.cleanup('prepare1',version='v1',account_ref='account1',inspect=inspect,
            restore=lambda cp:case.api.delete(url+'/cleanup'))
        assert cleaned['cleanup_status']=='complete' and cleaned['business_status']=='complete' and state['cleanups']==1
        case.preparation.cleanup('prepare1',version='v1',account_ref='account1',inspect=inspect,restore=lambda cp:case.api.delete(url+'/cleanup'))
        assert state['cleanups']==1
        # inspect writes are rejected before reaching the HTTP server.
        case=make_case()
        try:case.preparation.run('bad-read',version='v1',account_ref='account1',inspect=lambda cp:case.api.post(url+'/prepare'),prepare=crash)
        except R.ScriptAbort as exc:assert exc.reason_code=='recipe_inspection_wrote'
        else:raise AssertionError('inspect wrote')
        assert state['submits']==1
        # An absent read after an interrupted submission must never submit again.
        case=make_case()
        state['phase']='absent'
        unknown=case.preparation.run('prepare1',version='v1',account_ref='account1',inspect=inspect,prepare=crash,timeout_ms=0)
        assert unknown['status']=='resume_unknown' and state['submits']==1
        try:R._validate_case(case)
        except R.ScriptAbort as exc:assert exc.reason_code=='recipe_pending',exc.reason_code
        else:raise AssertionError('pending recipe passed final validation')
        server.shutdown();server.server_close();thread.join()
        print('PASS: durable lost-ACK recovery, original job/config, submit/resume/cleanup once, inspection read-only, no blind resubmit')
if __name__=='__main__':main()
