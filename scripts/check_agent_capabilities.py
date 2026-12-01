"""Isolated contract smoke with a real HTTP server and the real Allure renderer."""
from __future__ import annotations
import argparse
import base64
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.script_exec import Case, ScriptAbort
from mino_scout.runtime.allure_reports import AllureReports
from mino_scout.server_comm.protocol import ScriptRun


def run(renderer):
    with tempfile.TemporaryDirectory(prefix='mino-capabilities-') as temporary:
        root = Path(temporary)
        os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'scout-config')
        from environment_fixture import authenticate
        authenticate('smoke-owner')
        repo = root / 'repo'; repo.mkdir()
        (repo / 'config.yaml').write_text('apps: {}\n')
        (repo / 'C1.py').write_text('def run(case):\n    pass\n')
        requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                data = json.dumps({'code': 0, 'data': {'id': 42}, 'token': 'response-test-secret'}).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(data)
            def log_message(self, *_):
                pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            store = RecordStore(root / 'execution')
            payload = ScriptRun(run_id='run1', task_id='run1', attempt_id='attempt1', session_id='session1',
                                case_id='C1', sn='web:smoke', platform='web', repo_url='', owner_user_id='smoke-owner', script_path='C1.py')
            payload.device_hint = {'app_id': 'app1', 'app_key': 'WEB', 'env': 'test'}
            store.create('run1', 'attempt1', {**vars(payload), 'node_id': 'node1', 'execution_unit_id': 'unit1'}, 'digest')
            store.start('run1', 'attempt1')
            core = SimpleNamespace(node_id='node1', _recording=Recorder(store, 'run1', 'attempt1'))
            case = Case(core, payload, repo, deadline=time.monotonic() + 20, stop=None, debug_source='def run(case): pass')
            response = case.api.get(f'http://127.0.0.1:{server.server_port}/api', capture_fields=['code'])
            response.expect.status(200)
            response.expect.json_field('data.id', 42)
            response.expect.schema({'type': 'object', 'required': ['code']})
            response.expect.latency(10000)
            assert response.observed('data.id').data['value'] == 42
            try:
                response.expect.json_field('data.id', 43)
            except ScriptAbort as exc:
                assert exc.reason_code == 'assertion_failed'
            else:
                raise AssertionError('API mismatch did not fail')
            summary = store.finish('run1', 'attempt1', {'status': 'fail', 'reason_code': 'assertion_failed',
                'execution_started': 'yes', 'summary': 'expected API mismatch'})
            reports = AllureReports('smoke-owner', root=root / 'assets' / 'reports')
            source = reports.source(store, 'run1', 'attempt1')
            data = (reports._path(source['report_id']) / 'source.zip').read_bytes()
            reports.stage('report1', source['report_id'], offset=0, data_base64=base64.b64encode(data).decode(),
                          sha256=source['sha256'], size_bytes=source['size_bytes'])
            # Re-delivery is idempotent; conflicting bytes cannot overwrite imported sources.
            reports.stage('report1', source['report_id'], offset=0, data_base64=base64.b64encode(data).decode(),
                          sha256=source['sha256'], size_bytes=source['size_bytes'])
            expected = [{'case_id': 'C1', 'execution_unit_id': 'unit1', 'attempt_id': 'attempt1', 'status': 'fail'},
                        {'case_id': 'C2', 'execution_unit_id': 'unit2', 'attempt_id': '', 'status': 'pending'}]
            manifest = reports.build('report1', task_id='run1', expected=expected, sources=[source['report_id']], command=renderer)
            assert manifest['missing_units'] == ['unit2']
            assert manifest['expected_count'] == 2
            html = (reports._path('report1') / 'index.html').read_bytes()
            assert b'<html' in html.lower() and len(html) > 100000
            assert b'data-mino-report-sandbox="v2"' in html
            assert b'src="https://www.googletagmanager.com/' not in html
            assert hashlib.sha256(html).hexdigest() == manifest['html_sha256']
            assert not list(repo.rglob('allure*'))
            events = b''.join(path.read_bytes() for path in (reports._path('report1') / 'allure-results').glob('*json'))
            assert b'response-test-secret' not in events
            assert b'api_json_field' in events
            assert requests == ['/api']
            try:
                reports.build('invalid-roster', task_id='run1', expected=[expected[0], expected[0]], sources=[], command=renderer)
            except ValueError as exc:
                assert str(exc) == 'report_expected_duplicate'
            else:
                raise AssertionError('duplicate execution roster accepted')
            assert reports.build('report1', task_id='run1', expected=expected, sources=[source['report_id']], command=renderer) == manifest
            path = reports._path('report1') / 'index.html'
            path.write_bytes(b'corrupted-report')
            try:
                reports.build('report1', task_id='run1', expected=expected, sources=[source['report_id']], command=renderer)
            except ValueError as exc: assert str(exc) == 'report_integrity_failed'
            else: raise AssertionError('corrupted sealed report accepted')
            path.write_bytes(html)
            source_path = reports._path(source['report_id']) / 'source.zip'
            source_path.write_bytes(b'corrupted-source')
            try: reports.source(store, 'run1', 'attempt1')
            except ValueError as exc: assert str(exc) == 'report_source_integrity_failed'
            else: raise AssertionError('corrupted sealed source accepted')
            source_path.write_bytes(data)
            try:
                reports.read('../bad', 'index.html')
            except ValueError:
                pass
            else:
                raise AssertionError('report traversal accepted')
            print(json.dumps({'ok': True, 'http_requests': len(requests), 'assertions': summary['assertions'],
                              'allure_html_bytes': len(html), 'missing_units': manifest['missing_units'],
                              'checks': ['real_http', 'real_allure_render', 'schema', 'mismatch', 'redaction',
                                         'missing_coverage', 'idempotent_import', 'immutable_report', 'repo_clean', 'path_guard', 'sealed_html_integrity', 'sealed_source_integrity']}))
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--renderer', nargs='+', required=True)
    run(parser.parse_args().renderer)
