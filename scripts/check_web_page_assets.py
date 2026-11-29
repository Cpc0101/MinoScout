"""Real Chromium DOM capture, exact selector readback and local page-asset recovery."""
import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace, MethodType
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run():
    from playwright.sync_api import sync_playwright
    from mino_scout.core import ScoutCore
    from mino_scout.runtime.records import RecordStore, Recorder
    from mino_scout.runtime.script_exec import Case, ScriptAbort
    from mino_scout.runtime.page_assets import capture, use, derive
    from mino_scout.server_comm.protocol import ScriptRun
    from mino_scout.executors.playwright_executor import PlaywrightExecutor
    from mino_scout.platform.web import playwright_hub, dom_hierarchy
    with tempfile.TemporaryDirectory(prefix='mino-web-page-assets-') as temporary:
        root = Path(temporary); os.environ['MINO_SCOUT_DEV_HOME'] = str(root/'config')
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                data = b'<h1>Asset fixture</h1><label for="name">Name</label><input id="name" value="business value"><button>Submit</button><input type="password" value="private-secret">'
                self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page(); page.goto(url)
                hub = SimpleNamespace(current_page=lambda *a,**k: page)
                original = playwright_hub.get_hub, dom_hierarchy.get_hub
                playwright_hub.get_hub = dom_hierarchy.get_hub = lambda: hub
                try:
                    repo = root/'repo'; repo.mkdir(); (repo/'config.yaml').write_text(f'apps:\n  WEB:\n    platform: web\n    url: {url}\n')
                    (repo/'C1.py').write_text('def run(case): pass\n')
                    payload = ScriptRun(run_id='asset-run',task_id='asset-run',attempt_id='a1',session_id='s1',case_id='C1',
                        platform='web',sn='webfixture',repo_url='',script_path='C1.py',owner_user_id='owner')
                    payload.device_hint = {'app_key':'WEB','app_id':'app1','env':'test'}
                    store = RecordStore(root/'records'); store.create('asset-run','a1',{**vars(payload),'node_id':'fixture'},'digest'); store.start('asset-run','a1')
                    core = SimpleNamespace(executors={'playwright':PlaywrightExecutor()},_recording=Recorder(store,'asset-run','a1'))
                    core._hierarchy_fields = MethodType(ScoutCore._hierarchy_fields, core)
                    case = Case(core,payload,repo,deadline=time.monotonic()+60,stop=None,debug_source='def run(case): pass')
                    case.output_dir = root/'generated'; case._tested_build = 'fixture1'; app=case.init(case.config.WEB)
                    paths = {}
                    def publish(path, *, asset_id, version, **options):
                        paths[asset_id] = path
                        return {'asset_id':asset_id,'version':version,'role':'generated'}
                    assets = SimpleNamespace(case=case,publish=publish,fetch=lambda key,**kw:paths[key])
                    reference = capture(assets,app,'home')
                    contents = paths[reference['asset_id']].read_text()
                    assert 'private-secret' not in contents and 'business value' not in contents
                    selectors = json.loads(contents)['page']['controls']
                    assert any(c['locator_spec']['playwright']['selector'] == {'exact':True,'kind':'role','name':'Name','value':'textbox'} for c in selectors)
                    assert use(assets,app,reference['asset_id']) == 'home'
                    before = app._pages['home']; app._page_key = 'previous'
                    assets.publish = lambda *a,**k: (_ for _ in ()).throw(RuntimeError('publication unavailable'))
                    try: capture(assets,app,'home')
                    except RuntimeError: pass
                    else: raise AssertionError('failed publication accepted')
                    assert app._pages['home'] is before and app._page_key == 'previous'
                    page.get_by_role('button',name='Submit').evaluate("el => el.textContent = 'Continue'")
                    try: use(assets,app,reference['asset_id'])
                    except ScriptAbort: pass
                    else: raise AssertionError('stale selector reused')
                    case._latched_error = None
                    assets.publish = publish
                    recovered = capture(assets,app,'home')
                    assert recovered['asset_id'] != reference['asset_id']
                    assert use(assets,app,recovered['asset_id']) == 'home'
                    for nodes in ([{'text':{'invalid':1}}], [{'text':'x','visible':'yes'}], [{'text':'x'*2049}]):
                        try: derive(nodes,'web')
                        except ScriptAbort as exc: assert exc.reason_code == 'page_asset_observation_invalid'
                        else: raise AssertionError('invalid node accepted')
                    assert not list(repo.rglob('*.json'))
                    print(json.dumps({'ok':True,'backend':'real_chromium','browser_version':browser.version,'controls':len(selectors),
                        'checks':['real_scout_dom_capture','exact_role_name_mapping','real_selector_readback','reuse','secret_and_input_exclusion',
                            'publication_rollback','stale_rejection','agent_recapture_path','no_coordinate_fallback','bounded_field_types','repo_clean']}))
                finally:
                    playwright_hub.get_hub, dom_hierarchy.get_hub = original
                    browser.close()
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__ == '__main__': run()
