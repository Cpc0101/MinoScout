"""Two Scout-local outboxes compete while the real HTTP search index lags."""
from __future__ import annotations
from dataclasses import asdict
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import zipfile
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(prefix='mino-defect-coordinate-') as directory:
        root = Path(directory).resolve()
        os.environ['MINO_SCOUT_DEV_HOME'] = str(root/'scout')
        from mino_scout.runtime.defect_writeback import DefectOutbox, _destination, creation_destination
        from mino_scout.server_comm.script_records import ScriptRecords
        from mino_scout.server_comm import protocol as P
        state={'creates':0,'comments':[],'attachments':[],'visible':False,'fault':False,'issues':{}}
        guard=threading.Lock(); bridge_lock=threading.Lock(); claims={}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def reply(self,value,status=200):
                data=json.dumps(value).encode();self.send_response(status);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            def do_GET(self):
                if '/comment' in self.path: return self.reply({'comments':[{'body':body} for body in state['comments']],'total':len(state['comments'])})
                return self.reply({'fields':{'attachment':[{'filename':name} for name in state['attachments']]}})
            def do_POST(self):
                data=self.rfile.read(int(self.headers['Content-Length']))
                if self.path.endswith('/attachments'):
                    name=data.split(b'filename="',1)[1].split(b'"',1)[0].decode();state['attachments'].append(name);return self.reply([])
                body=json.loads(data)
                if self.path.endswith('/search/jql'):
                    issues=[{'key':issue} for fingerprint,issue in state['issues'].items() if state['visible'] and fingerprint in body['jql']]
                    return self.reply({'issues':issues,'isLast':True})
                if self.path.endswith('/comment'):
                    state['comments'].append(body['body']);return self.reply({'id':'comment'})
                fingerprint=body['fields']['labels'][0].removeprefix('mino-')
                with guard:
                    state['creates']+=1;issue='X-'+str(state['creates']);state['issues'][fingerprint]=issue
                time.sleep(.25)
                return self.reply({} if state['fault'] else {'key':issue},500 if state['fault'] else 201)
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        server_thread=threading.Thread(target=server.serve_forever,daemon=True);server_thread.start()
        profile={'provider':'jira','base_url':f'http://127.0.0.1:{server.server_port}','project_key':'X','enabled':True,'username':'fixture','token':'fixture-token','issue_type':'Bug'}
        assert creation_destination(profile)==creation_destination({**profile,'attachment_field':'other','template_id':123,'username':'different','token':'different'})
        def publisher(node):
            manager=ScriptRecords.__new__(ScriptRecords); manager.origin='http://127.0.0.1:50101'
            def call(request,timeout):
                if '--bridge' in sys.argv:
                    with bridge_lock:
                        print(json.dumps({'node_id':node,'request':asdict(request)}), flush=True)
                        reply=json.loads(sys.stdin.readline())
                        reply['status']=P.EventStatus(reply['status'])
                        return P.Result(**reply)
                params=request.params;key=(params['destination_hash'],params['fingerprint'])
                with guard:
                    claim=claims.setdefault(key,{'node':node,'job':params['job_id'],'issue':''})
                    if params['op']=='publish':
                        assert not claim['issue'] or claim['issue']==params['issue'];claim['issue']=params['issue']
                    result={'contract':'defect_creation.v1','claim_id':'a'*64,'issue':claim['issue'],'state':'published' if claim['issue'] else 'claimed',
                        'can_create':not claim['issue'] and claim['node']==node and claim['job']==params['job_id']}
                return P.Result(run_id=request.run_id,step_idx=request.step_idx,status=P.EventStatus.PASS,data=result)
            manager.core=SimpleNamespace(nexus_call=call)
            manager.origin='http://127.0.0.1:50101'
            return manager._coordinate_defect
        def create_box(node,fingerprint):
            box=DefectOutbox('owner',root=root/(node+fingerprint[:2]))
            path=box.root/('mino-evidence-'+node+'-'+fingerprint[:2]+'.zip')
            with zipfile.ZipFile(path,'w') as archive:archive.writestr('evidence.json','{}')
            value={'fingerprint':fingerprint,'occurrence':'MINO:task:'+node+fingerprint[:2],'task_id':'task','attempt_id':node,
                'case_id':'C1','title':'Recorded mismatch','classification':'suspected_product','preconditions':[],'steps':[],
                'expected':'right','actual':'wrong','environment':{},'tested_build':'','revision':'a'*40,'source_hash':'b'*64,
                'observation_id':'fixture','source_record':{'node_id':node,'session_id':'s-'+node}}
            box.enqueue('jira',value,destination=_destination(profile),evidence=path)
            return box
        def flush(box,node):box.flush({'jira':profile},coordinate=publisher(node))
        def due(box):
            with box.db() as db:db.execute('UPDATE jobs SET next_at=0')
        try:
            a,b=create_box('nodea','f'*64),create_box('nodeb','f'*64)
            threads=[threading.Thread(target=flush,args=(box,node)) for box,node in [(a,'nodea'),(b,'nodeb')]]
            for thread in threads:thread.start()
            for thread in threads:thread.join(10);assert not thread.is_alive()
            assert state['creates']==1
            # The HTTP search still returns nothing. The published claim supplies the actual issue receipt.
            for box,node in [(a,'nodea'),(b,'nodeb')]:due(box);flush(box,node)
            assert state['creates']==1 and len(state['comments'])==len(state['attachments'])==2
            assert all(box.list('task')[0]['state']=='synced' for box in [a,b])
            state['fault']=True
            a,b=create_box('nodea','e'*64),create_box('nodeb','e'*64)
            flush(a,'nodea');flush(b,'nodeb')
            assert state['creates']==2 and a.list('task')[0]['state']=='unknown'
            for _ in range(2):
                due(a);due(b);flush(a,'nodea');flush(b,'nodeb')
            assert state['creates']==2, 'unknown create was replayed or transferred'
            state.update(fault=False,visible=True)
            due(b);flush(b,'nodeb');due(a);flush(a,'nodea')
            assert state['creates']==2 and all(box.list('task')[0]['state']=='synced' for box in [a,b])
            # Production callback rejects missing acknowledgement before any provider create.
            c=create_box('nodec','c'*64)
            manager=ScriptRecords.__new__(ScriptRecords); manager.origin='http://127.0.0.1:50101';manager.core=SimpleNamespace(nexus_call=lambda *_:None)
            c.flush({'jira':profile},coordinate=manager._coordinate_defect)
            assert c.list('task')[0]['reason']=='defect_coordination_unavailable' and state['creates']==2
            print(json.dumps({'ok':True,'created_issues':2,'checks':['concurrent_scout_roots','real_jira_http','lagging_search_index',
                'single_creation','each_occurrence_evidence','unknown_write_never_transferred','read_only_recovery','missing_coordination_no_create','creation_scope_ignores_credentials_and_attachments']}))
        finally:server.shutdown();server.server_close();server_thread.join(5)


if __name__=='__main__':main()
