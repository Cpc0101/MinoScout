"""Real API workers with loopback HTTP; the private dispatch fixture also supports Web."""
from __future__ import annotations

from dataclasses import asdict
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    web = '--web' in sys.argv and '--serve' in sys.argv
    platform = 'web' if web else 'api'
    executor_id = 'playwright' if web else 'api'
    with tempfile.TemporaryDirectory(prefix='mino-dispatch-target-') as temporary:
        base = Path(temporary).resolve()
        os.environ['MINO_SCOUT_DEV_HOME'] = str(base / 'scout')
        from mino_scout.config import config_dir, save_config
        assert config_dir().resolve().is_relative_to(base)
        save_config({'scout_id': 'apifixture'})
        from mino_scout.core import ScoutCore
        from mino_scout.executors.api_executor import ApiExecutor
        from mino_scout.executors.base import DeviceRef
        from mino_scout.runtime.input_contract import runtime_input_capabilities
        from mino_scout.runtime.platform_contract import device_identity, runtime_capabilities_contract
        from mino_scout.runtime.records import RecordStore
        from mino_scout.runtime.testing_settings import TestingSettings
        from mino_scout.server_comm import protocol as P
        from mino_scout.server_comm.script_records import ScriptRecords
        from mino_scout.runtime.script_check import check_repo
        counts = {'health': 0, 'submit': 0, 'lost': 0, 'auth': 0, 'web_open': 0}
        token = 'fixture-private-token'
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                if web:
                    if self.path != '/':
                        self.send_error(404)
                        return
                    counts['web_open'] += 1
                    content = b'<h1>Team fixture</h1><p>READY</p><p>Role: owner</p>'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.send_header('Content-Length', str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                counts['health'] += 1
                self.reply({'ready': True})
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                if self.path == '/lost':
                    counts['lost'] += 1
                    self.close_connection = True
                    return
                counts['submit'] += 1
                if self.headers.get('Authorization') == 'Bearer ' + token:
                    counts['auth'] += 1
                self.reply({'number': payload['number'], 'token': token})
            def reply(self, payload):
                content = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        repo = base / 'repo'
        scripts = repo / 'tests/API'
        scripts.mkdir(parents=True)
        (repo / 'config.yaml').write_text(f'apps:\n  service:\n    platform: {platform}\n    app_id: api-app\n    url: {url}\n')
        source = {'case_id': 'C1', 'preconditions': 'P1: Service is ready', 'steps': 'S1: Submit the input', 'expectations': 'E1: Response number matches the input'}
        if web:
            source = {'case_id': 'C1', 'preconditions': '', 'steps': 'S1: Open the team page',
                      'expectations': 'E1: READY is displayed'}
        from mino_scout.plugins.state import plugin_dir
        plugin = plugin_dir('cli', 'feishu')
        assert plugin.resolve().is_relative_to(base)
        home = plugin / '.authorization'
        home.mkdir(parents=True)
        (plugin / '.installed').write_text('fixture-only')
        (home / 'config.json').write_text('{}')
        (home / 'mino-status.json').write_text('{"state":"authorized"}')
        entry = plugin / 'invoke'
        entry.write_text('#!' + sys.executable + '\nimport sys,json\n' +
            "source = " + repr(source) + "\n" +
            "args = sys.argv[1:]\n" +
            "if args[:2] == ['auth','status']: data={'identity':'bot','verified':True}\n" +
            "elif '+workbook-info' in args: data={'sheets':[{'sheet_id':'fixture','index':0}]}\n" +
            "elif '+cells-get' in args: data={'ranges':[{'actual_range':'A2:D2','row_indices':[2],'col_indices':['A','B','C','D'],'cells':[[{'value':source[k]} for k in ('case_id','preconditions','steps','expectations')]]}],'revision':1}\n" +
            "else: raise RuntimeError('unexpected synthetic source CLI request')\n" +
            "print(json.dumps({'data':data}))\n")
        entry.chmod(0o700)
        binding = {'kind': 'feishu_sheet', 'url': 'https://offline.feishu.cn/sheets/FIXTURE', 'sheet_id': 'fixture',
            'range': 'A2:D2', 'case_id': 'C1', 'columns': {'case_id': 'A', 'preconditions': 'B', 'steps': 'C', 'expectations': 'D'}}
        header = 'CASE_SOURCE = ' + repr(binding) + "\nRUN_PURPOSE = 'regression'\nMODEL_POLICY = {'mode': 'off'}\nCASE_ACTIONS = {'S1': ['api.request']}\n"
        body = '''def run(case):
    with case.nexus.prep('Service is ready', source_ref='P1'):
        case.api.get('health').expect.status(200)
    with case.nexus.do('Submit input', source_ref='S1'):
        response = case.api.post('submit', profile='service', json={'number': case.data.get('number')}, capture_fields=['number'])
    with case.nexus.check('Read result', source_ref='E1'):
        response.expect.json_field('number', case.data.get('number'))
'''
        if web:
            header = header.replace('api.request', 'launch_app')
            body = '''def run(case):
    app = case.init(case.config.service)
    with case.nexus.prep('Public fixture page; no account or preparation required'):
        pass
    with case.nexus.do('Open team page', source_ref='S1'):
        app.launch()
    with case.nexus.check('Read readiness', source_ref='E1'):
        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)
'''
        (scripts / 'C1.py').write_text(header + body)
        findings = check_repo(repo, require_cases=True)
        assert not [f for f in findings if f.severity != 'info'], [str(f) for f in findings]
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
        git('init', '-q'); git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Disposable API fixture')
        revision = git('rev-parse', 'HEAD')
        owner = 'apifixtureowner'
        from environment_fixture import authenticate
        authenticate(owner)
        TestingSettings(owner).update({'api_profiles': {'service': {'base_url': url, 'auth': {'type': 'bearer', 'token': token}}}})
        if web:
            from mino_scout.executors.playwright_executor import PlaywrightExecutor
            executor = PlaywrightExecutor()
        else:
            executor = ApiExecutor()
        core = ScoutCore({executor_id: executor}, node_id='apifixture')
        manifests = core.discover_devices()
        assert len(manifests) == 1 and manifests[0].platform == platform
        sn = manifests[0].sn
        device_identity({k: v for k, v in asdict(manifests[0]).items() if not k == 'os' or v},
                        node_id=core.node_id, host={'os': 'mac'})
        runtime_capabilities_contract(runtime_input_capabilities(), system='mac')
        if not web:
            assert sn == 'apiapifixture' and DeviceRef(sn, platform='api').compatible_executors == frozenset({'api'})
            for capability in ('screenshot', 'hierarchy', 'tap_xy', 'launch_app', 'v5.observe'):
                rejected = core.execute(P.Execute(run_id='no-ui', step_idx=-1, sn=sn, platform='api', capability_id=capability))
                assert rejected.raw_response['execution']['reason_code'] == 'api_ui_forbidden'
        store = RecordStore(base / 'records')
        calls = []
        def nexus_call(request, timeout):
            calls.append(request.capability_id)
            data = {'occupied': True, 'sn': 'apiapifixture', 'node_id': 'apifixture'} if request.capability_id == 'script.lease' else {}
            return P.Result(run_id=request.run_id, step_idx=request.step_idx, status=P.EventStatus.PASS, executor_used='nexus', data=data)
        core.nexus_call = nexus_call
        manager = ScriptRecords(core, store, owner, 'api-fixture-profile')
        core.binding_guard.set_connection("api-fixture-generation")
        manager.connection(True, "api-fixture-generation")
        def payload(name, number, *, script_revision=revision, request_path='submit', plan=True):
            p = P.ScriptRun(run_id='api-run', session_id=name, task_id='api-run', attempt_id=name,
                case_id='C1', sn='apiapifixture', platform='api', repo_url=str(repo), revision=script_revision,
                script_path='tests/API/C1.py', owner_user_id=owner, testing_owner_user_id=owner,
                execution_unit_id='unit-' + name, matrix_variant_id=name, inputs={'number': number}, execution_timeout_sec=30)
            p.execution_contract = {'contract': 'case_execution.v1', 'workflow_id': 'fixture-workflow', 'source_read_id': 'fixture-read',
                'source_content_hash': 'b'*64, 'source_text': source, 'source_text_hash': P.execution_digest(source),
                'script_commit': script_revision, 'inputs_hash': P.execution_digest(p.inputs), 'environment_hash': 'e'*64,
                'target': {'app_id': 'api-app', 'platform': 'api', 'environment': 'test', 'surface': 'api-surface', 'package': url, 'build': '', 'sn': p.sn},
                'knowledge': {'as_of': '2026-11-29T00:00:00+00:00', 'context_id': '', 'context_hash': P.execution_digest([]), 'status': 'checked', 'items': [], 'required_refs': []}}
            if plan:
                p.execution_contract['verification_plan'] = {'review_ref': 'fixture-reviewed', 'items': [{'id': 'E1', 'source_ref': 'E1',
                    'text': 'Response number matches the input', 'object': {'app_key': 'api', 'control': url + '/' + request_path, 'field': 'number', 'text': ''},
                    'triggers': [{'source_ref': 'S1', 'app_key': 'api', 'capability': 'api.request', 'control': url + '/' + request_path}], 'knowledge_refs': []}]}
            return p
        def request(p):
            return P.Execute(run_id=p.run_id, step_idx=-1, sn=p.sn, platform=p.platform, capability_id='script.submit', params=P.dump_script_run(p),
                device_hint={'env': 'test', 'app_id': 'api-app', 'app_key': 'service', 'package': url, 'surface': 'api-surface'})
        def run(p):
            req = request(p)
            accepted = manager.submit(req)
            assert accepted['status'] in {'queued', 'accepted', 'running', 'pass', 'blocked', 'fail'}, accepted
            deadline = time.monotonic() + 40
            while not store.status(p.task_id, p.attempt_id)['sealed'] and time.monotonic() < deadline:
                time.sleep(0.05)
            result = store.status(p.task_id, p.attempt_id)
            assert result['sealed'], result
            while p.attempt_id in manager.jobs and time.monotonic() < deadline:
                time.sleep(0.05)
            return result
        results = []
        try:
            if '--serve' in sys.argv:
                from api_bridge_fixture import serve
                verification = ({'review_ref': 'fixture-reviewed', 'items': [{'id': 'E1', 'source_ref': 'E1',
                    'text': 'READY is displayed', 'object': {'app_key': 'service', 'control': '', 'field': 'text_present', 'text': 'READY'},
                    'triggers': [{'source_ref': 'S1', 'app_key': 'service', 'capability': 'launch_app', 'control': ''}],
                    'knowledge_refs': []}]} if web else payload('fixture', 1).execution_contract['verification_plan'])
                serve(core, manager, {'repo': str(repo), 'revision': revision, 'url': url, 'source': source,
                    'owner': owner, 'devices': [asdict(device) for device in manifests], 'capabilities': runtime_input_capabilities(),
                    'verification_plan': verification}, counts)
                return
            for name, number in [('first', 3), ('second', 9)]:
                p = payload(name, number)
                result = run(p)
                assert result['status'] == 'pass', result
                before = dict(counts)
                assert manager.submit(request(p))['status'] == 'pass'
                assert counts == before, 'duplicate attempt resent HTTP'
                events = store.events(p.task_id, p.attempt_id, limit=200)['items']
                kinds = [e['type'] for e in events]
                assert 'run/admission' in kinds and 'api/response' in kinds and 'assertion/result' in kinds, kinds
                assert not set(kinds) & {'observe/screen', 'screenshot', 'tool/intent', 'browser/observation'}, kinds
                assert token not in json.dumps(events), 'credential leaked into execution record'
                metadata = store.metadata(p.task_id, p.attempt_id)
                assert not list(repo.rglob('allure-results')) and not list(repo.rglob('report.zip'))
                assert 'source_workspace' not in metadata
                assert not list((base / 'script-scratch').glob('[0-9a-f]' * 32))
                results.append({'summary': result, 'events': events, 'metadata': metadata})
            assert counts['submit'] == counts['auth'] == 2, counts
            # Actual lost write acknowledgement is isolated and never retried.
            (scripts / 'C1.py').write_text(header + body.replace("post('submit'", "post('lost'"))
            git('add', '.'); git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Lost acknowledgement')
            result = run(payload('lost', 7, script_revision=git('rev-parse', 'HEAD'), request_path='lost'))
            assert result['status'] == 'blocked' and result['reason_code'] == 'api_write_outcome_unknown' and result['resource_isolated'], result
            assert counts['lost'] == 1
            # Real worker import gate fails before touching HTTP.
            (scripts / 'C1.py').write_text('import subprocess\n' + header + body)
            git('add', '.'); git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Forbidden import')
            before = dict(counts)
            result = run(payload('forbidden', 5, script_revision=git('rev-parse', 'HEAD')))
            assert result['reason_code'] == 'script_admission_failed' and counts == before, result
            # UI initialization is blocked without contacting any driver.
            (scripts / 'C1.py').write_text(header + body.replace('def run(case):', 'def run(case):\n    app = case.init(case.config.service)'))
            git('add', '.'); git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'API has no UI')
            result = run(payload('ui', 5, script_revision=git('rev-parse', 'HEAD')))
            assert result['reason_code'] == 'api_ui_forbidden' and counts == before, result
            (scripts / 'C1.py').write_text(header + body.replace("get('health')", "get('https://example.invalid/health')"))
            git('add', '.'); git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Foreign origin rejected')
            result = run(payload('foreign-origin', 5, script_revision=git('rev-parse', 'HEAD')))
            assert result['reason_code'] == 'api_target_origin_mismatch' and counts == before, result
            TestingSettings(owner).update({'api_profiles': {'service': {'base_url': 'https://example.invalid'}}})
            (scripts / 'C1.py').write_text(header + body)
            git('add', '.'); git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Wrong profile environment')
            result = run(payload('wrong-profile', 5, script_revision=git('rev-parse', 'HEAD')))
            assert result['reason_code'] == 'api_profile_environment_mismatch' and counts['submit'] == before['submit'], result
            if '--output' in sys.argv:
                Path(sys.argv[sys.argv.index('--output') + 1]).write_text(json.dumps(results))
            print(json.dumps({'ok': True, 'counts': counts, 'matrix_instances': 2, 'checks': ['api_only_manifest', 'capability_contract',
                'real_spawn_workers', 'fixed_git_checkout', 'static_admission', 'runtime_inputs', 'frozen_verification_plan', 'owner_profiles',
                'durable_records', 'synthetic_source_cli_subprocess', 'no_ui_actions', 'no_credentials', 'no_repo_reports', 'duplicate_no_replay', 'lost_write_no_retry', 'import_gate', 'ui_forbidden', 'core_ui_rejection', 'foreign_origin_rejection', 'profile_environment_rejection']}))
        finally:
            manager.close()
            manager._postrun_worker.join(5)
            server.shutdown(); server.server_close(); thread.join(5)
            core._pool.shutdown(wait=True)
            for pool in core._pw_shards:
                pool.shutdown(wait=True)


if __name__ == '__main__':
    main()
