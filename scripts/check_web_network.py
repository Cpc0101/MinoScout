"""Real pinned Chromium/HTTP fault checks; a local fixture, not production UI acceptance."""
from __future__ import annotations
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run():
    from playwright.sync_api import sync_playwright
    from mino_scout.runtime.records import RecordStore, Recorder
    from mino_scout.runtime.script_exec import Case
    from mino_scout.server_comm.protocol import ScriptRun
    from mino_scout.platform.web.playwright_observability import WebObservability
    from mino_scout.executors.playwright_executor import PlaywrightExecutor
    with tempfile.TemporaryDirectory(prefix='mino-web-network-') as temporary:
        root = Path(temporary); os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'config')
        body = json.dumps({'data': {'id': 42}, 'padding': 'x'*50000, 'token': 'web-secret'}).encode()
        requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *_): pass
            def do_GET(self):
                requests.append(('GET', self.path))
                content = body if self.path.startswith('/api') else b'<html><body>network fixture</body></html>'
                self.send_response(200); self.send_header('Content-Length', str(len(content))); self.send_header('Content-Type', 'application/json' if self.path.startswith('/api') else 'text/html'); self.end_headers(); self.wfile.write(content)
            def do_POST(self):
                data = self.rfile.read(int(self.headers.get('Content-Length', 0))); requests.append(('POST',len(data)))
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(body)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, **({"executable_path": os.environ["MINO_CHECK_CHROMIUM"]} if os.environ.get("MINO_CHECK_CHROMIUM") else {}))
                context = browser.new_context(service_workers='block'); page = context.new_page()
                sink = []
                observer = WebObservability(page, {'actor':'default','context_id':'default','page_id':'main'}, {}, evidence_sink=lambda kind,data:sink.append((kind,data)))
                page.goto(url)
                # Only the hub lookup is replaced; real PlaywrightExecutor and Chromium do the effects.
                hub = SimpleNamespace(current_observability=lambda *a,**kw: observer,
                                      current_page=lambda *a,**kw: page, release_pressed_keys=lambda *a,**kw: None)
                import mino_scout.executors.playwright_executor as executor_module
                previous = executor_module.get_hub; executor_module.get_hub = lambda: hub
                repo = root/'repo'; repo.mkdir(); (repo/'config.yaml').write_text(f'apps:\n  WEB:\n    platform: web\n    url: {url}\n')
                (repo/'C1.py').write_text('def run(case): pass\n')
                store = RecordStore(root/'records')
                payload = ScriptRun(run_id='web-run',task_id='web-run',attempt_id='a1',session_id='s1',case_id='C1',platform='web',sn='webfixture',repo_url='',script_path='C1.py',owner_user_id='owner',web_capabilities=['network_observation','network_conditions'])
                payload.device_hint={'app_key':'WEB','app_id':'app1','env':'test'}
                store.create('web-run','a1',{**vars(payload),'node_id':'fixture'},'digest'); store.start('web-run','a1')
                core = SimpleNamespace(executors={'playwright':PlaywrightExecutor()},_recording=Recorder(store,'web-run','a1'))
                case = Case(core,payload,repo,deadline=time.monotonic()+60,stop=None,debug_source='def run(case): pass'); app=case.init(case.config.WEB)
                def fetch(method='GET'):
                    return page.evaluate("""async method => {
                        try { const response=await fetch('/api?fresh=' + Math.random(), {method, cache:'no-store', ...(method === 'POST' ? {body:'x'.repeat(32768)} : {})}); return {status:response.status, size:(await response.text()).length}; }
                        catch(error) { return {error:String(error)}; }
                    }""", method)
                try:
                    with app.network.expect_response(method='GET',path='/api',capture_fields=['data.id']) as response: assert fetch()['status']==200
                    response.expect.status(200); response.expect.json_field('data.id',42); response.expect.latency(10000)
                    with app.network.conditions(latency_ms=200, download_bps=65536):
                        with app.network.expect_response(method='GET',path='/api',capture_fields=['data.id']) as response: assert fetch()['status']==200
                        response.expect.conditions(latency_ms=200,download_bps=65536)
                        response.expect.latency(10000,min_ms=700)
                    with app.network.conditions(upload_bps=32768):
                        with app.network.expect_response(method='POST',path='/api',capture_fields=['data.id']) as response: assert fetch('POST')['status']==200
                        response.expect.conditions(upload_bps=32768)
                    before=len(requests)
                    with app.network.conditions(offline=True):
                        assert page.evaluate('navigator.onLine') is False
                        with app.network.expect_failure(method='GET',path='/api') as response: assert fetch().get('error')
                        response.expect.failure('offline'); response.expect.conditions(offline=True)
                        assert len(requests)==before
                    assert page.evaluate('navigator.onLine') is True and fetch()['status']==200
                    app._web_network_conditions.close()
                    assert observer.network_conditions.closed and page.evaluate('navigator.onLine') is True
                    assert 'web-secret' not in json.dumps(sink)
                    print(json.dumps({'ok':True,'backend':'real_chromium_cdp','browser_version':browser.version,'http_requests':len(requests),
                        'checks':['original_executor_dispatch','registered_response','real_http','read_only_status_json','actual_download_latency','actual_upload',
                                  'offline_navigator_readback','offline_no_http_sent','frozen_fault_assertions','finally_restore','bounded_redacted_events']}))
                except Exception:
                    print(json.dumps(sink[-12:],ensure_ascii=False),file=sys.stderr); raise
                finally:
                    executor_module.get_hub=previous; context.close(); browser.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__=='__main__': run()
