"""Private-pipe Scout report peer with real HTTP assertions and immutable legacy sources."""
from __future__ import annotations
import argparse
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import zipfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def serve(root, node, renderer):
    os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'config')
    from environment_fixture import authenticate
    authenticate('report-owner')
    from mino_scout.runtime.records import RecordStore, Recorder
    from mino_scout.runtime.allure_reports import AllureReports, _json, _sha
    from mino_scout.runtime.testing_settings import TestingSettings
    from mino_scout.runtime.script_exec import Case, ScriptAbort
    from mino_scout.server_comm.script_records import ScriptRecords
    from mino_scout.server_comm.protocol import ScriptRun
    root.mkdir(parents=True, exist_ok=True)
    repo = root / 'script-repo'; repo.mkdir(exist_ok=True)
    (repo / 'config.yaml').write_text('apps: {}\n')
    store = RecordStore(root / 'execution')
    TestingSettings('report-owner').update({'report': {'command': renderer}})
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            body = json.dumps({'number': 7, 'token': 'never-store-response-secret'}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    payload = ScriptRun(run_id='multi-report', task_id='multi-report', attempt_id='a-' + node, session_id='s-' + node,
        case_id='C1', sn='web' + node, platform='web', repo_url='', owner_user_id='report-owner', script_path='C1.py')
    store.create(payload.task_id, payload.attempt_id, {**vars(payload), 'node_id': node,
        'execution_unit_id': 'u-' + node, 'matrix_variant_id': node}, 'fixture')
    store.start(payload.task_id, payload.attempt_id)
    case = Case(SimpleNamespace(node_id=node, _recording=Recorder(store, payload.task_id, payload.attempt_id)),
        payload, repo, deadline=time.monotonic() + 20, stop=None, debug_source='def run(case): pass')
    response = case.api.get(f'http://127.0.0.1:{server.server_port}/result')
    response.expect.status(200)
    try: response.expect.json_field('number', 8)
    except ScriptAbort as exc: assert exc.reason_code == 'assertion_failed'
    else: raise AssertionError('real HTTP assertion mismatch did not fail')
    # A >256KiB source forces actual transfer across multiple bounded RPC chunks.
    store.artifact(payload.task_id, payload.attempt_id, os.urandom(300000), 'application/octet-stream')
    summary = store.finish(payload.task_id, payload.attempt_id, {'status': 'fail', 'reason_code': 'assertion_failed',
        'execution_started': 'yes', 'summary': 'real HTTP field mismatch'})
    reports = AllureReports('report-owner')
    source = reports.source(store, payload.task_id, payload.attempt_id)
    old_id = 'source_' + _sha(_json([payload.task_id, payload.attempt_id]))
    legacy = reports._path(old_id); legacy.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(reports._path(source['report_id']) / 'source.zip') as archive:
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as old:
            for name in archive.namelist():
                data = archive.read(name)
                if name.endswith('-result.json'):
                    result = json.loads(data)
                    result['labels'] = [label for label in result['labels'] if label['name'] not in {'executionUnitId', 'matrixVariantId'}]
                    data = _json(result)
                old.writestr(name, data)
    old_bytes = out.getvalue()
    (legacy / 'source.zip').write_bytes(old_bytes)
    old_manifest = {**source, 'report_id': old_id, 'sha256': _sha(old_bytes), 'size_bytes': len(old_bytes)}
    old_manifest.pop('source_contract_version', None)
    (legacy / 'manifest.json').write_bytes(_json(old_manifest))
    # Regeneration reads the original record, never edits the legacy ZIP or guesses a unit.
    import shutil
    shutil.rmtree(reports._path(source['report_id']))
    regenerated = reports.source(store, payload.task_id, payload.attempt_id)
    assert regenerated['source_contract_version'] == 2 and regenerated['report_id'] != old_id
    assert (legacy / 'source.zip').read_bytes() == old_bytes
    orphan = ScriptRun(run_id='legacy-only', task_id='legacy-only', attempt_id='legacy-' + node, session_id='legacy-s-' + node,
        case_id='C2', sn=payload.sn, platform='web', repo_url='', owner_user_id='report-owner')
    store.create(orphan.task_id, orphan.attempt_id, {**vars(orphan), 'node_id': node}, 'fixture')
    store.finish(orphan.task_id, orphan.attempt_id, {'status': 'blocked', 'execution_started': 'no'})
    try: reports.source(store, orphan.task_id, orphan.attempt_id)
    except ValueError as exc: assert str(exc) == 'report_source_execution_identity_missing'
    else: raise AssertionError('legacy source without unit was fabricated')
    manager = ScriptRecords.__new__(ScriptRecords)
    manager.store, manager.owner = store, 'report-owner'
    manager.origin = 'http://127.0.0.1:50101'
    print(json.dumps({'ready': True, 'summary': summary, 'metadata': store.metadata(payload.task_id, payload.attempt_id),
        'legacy_preserved': True, 'legacy_without_identity_rejected': True}), flush=True)
    try:
        for line in sys.stdin:
            request = json.loads(line)
            if request.get('op') == 'stop': break
            try:
                value = manager.read(request['capability'], request['params'])
                reply = {'ok': True, 'data': value}
            except (OSError, ValueError, PermissionError) as exc:
                reply = {'ok': False, 'error': str(exc)}
            print(json.dumps(reply), flush=True)
    finally:
        assert not list(repo.rglob('*allure*'))
        assert hashlib.sha256((legacy / 'source.zip').read_bytes()).hexdigest() == _sha(old_bytes)
        server.shutdown(); server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--node', required=True)
    parser.add_argument('--renderer', nargs='+', required=True)
    args = parser.parse_args()
    serve(args.root, args.node, args.renderer)
