"""Real HTTP pagination fixtures for read-only Jira/Meego duplicate and occurrence checks."""
import http.server
import json
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.defect_writeback import Jira, Meego, PublicationError


def run():
    calls=[]; mode={'jira':'normal','meego':'normal'}
    fingerprint='a'*64; marker='[MINO:'+fingerprint+']'
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def reply(self,data):
            raw=json.dumps(data).encode(); self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])));calls.append(('POST',self.path,body))
            if self.path=='/open_api/authen/plugin_token':return self.reply({'err_code':0,'data':{'token':'fixture'}})
            if self.path=='/rest/api/3/search/jql':
                if not body.get('nextPageToken'):return self.reply({'issues':[{'key':'X-1'}],'nextPageToken':'page2','isLast':False})
                if mode['jira']=='repeat':return self.reply({'issues':[{'key':'X-1'}],'nextPageToken':'page2','isLast':False})
                return self.reply({'issues':[{'key':'X-2'}] if mode['jira']=='duplicate' else [],'isLast':True})
            if self.path.endswith('/filter'):
                if mode['meego']=='small':
                    page=body['page_num']
                    return self.reply({'err_code':0,'data':[{'id':i+1,'name':'unrelated'} for i in range(10)] if page==1 else [{'id':51,'name':marker}], 'pagination':{'page_num':page,'page_size':10,'total':11}})
                if body['page_num']==1:return self.reply({'err_code':0,'data':[{'id':i+1,'name':'unrelated'} for i in range(50)]})
                if mode['meego']=='repeat':return self.reply({'err_code':0,'data':[{'id':i+1,'name':'unrelated'} for i in range(50)]})
                return self.reply({'err_code':0,'data':[{'id':51,'name':marker}] + ([{'id':52,'name':marker}] if mode['meego']=='duplicate' else [])})
            raise AssertionError('unexpected write path')
        def do_GET(self):
            parsed=urlsplit(self.path);args=parse_qs(parsed.query);calls.append(('GET',parsed.path,args))
            if parsed.path.endswith('/comment'):
                start=int(args['startAt'][0]);return self.reply({'comments':[{'body':'old'} for _ in range(100)] if not start else [{'body':'occurrence'}], 'total':101})
            if parsed.path.endswith('/comments'):
                page=int(args['page_num'][0])
                if mode['meego']=='small':return self.reply({'err_code':0,'data':[{'content':'old'} for _ in range(10)] if page==1 else [{'content':'occurrence'}], 'pagination':{'page_num':page,'page_size':10,'total':11}})
                return self.reply({'err_code':0,'data':[{'content':'old'} for _ in range(100)] if page==1 else [{'content':'occurrence'}]})
            raise AssertionError('unexpected read path')
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url=f'http://127.0.0.1:{server.server_port}'
    jira=Jira({'base_url':url,'username':'fixture','token':'fixture','project_key':'X'})
    meego=Meego({'base_url':url,'plugin_id':'fixture','plugin_secret':'fixture','user_key':'fixture','project_key':'X','work_item_type':'bug'})
    try:
        assert jira.find({'fingerprint':fingerprint})=='X-1'
        assert meego.find({'fingerprint':fingerprint})=='51'
        assert jira.has_occurrence('X-1','occurrence') and meego.has_occurrence('51','occurrence')
        mode['meego']='small'
        assert meego.find({'fingerprint':fingerprint})=='51' and meego.has_occurrence('51','occurrence')
        for provider,key in ((jira,'jira'),(meego,'meego')):
            for fault,reason in (('duplicate','defect_duplicate_detected'),('repeat','defect_search_incomplete')):
                mode[key]=fault
                try:provider.find({'fingerprint':fingerprint})
                except PublicationError as exc:assert str(exc)==reason
                else:raise AssertionError('incomplete/duplicate search accepted')
        assert not any(path.endswith('/create') or path.endswith('/issue') for _,path,_ in calls)
        print(json.dumps({'ok':True,'http_requests':len(calls),'checks':['jira_next_page_token','meego_filter_pages',
            'jira_comment_pages','meego_comment_pages','duplicates_rejected','repeated_cursor_rejected','read_only_search_no_creation','echoed_page_size_not_requested_size']}))
    finally:jira.close();meego.close();server.shutdown();server.server_close();thread.join()


if __name__=='__main__':run()
