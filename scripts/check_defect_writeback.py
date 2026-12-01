"""Isolated publication smoke using HTTP fixtures, sealed records and durable reconciliation."""
from __future__ import annotations
import http.server
import json
import os
import sys
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.script_exec import Case, ScriptAbort
from mino_scout.runtime.testing_settings import TestingSettings
from mino_scout.runtime.defect_writeback import DefectOutbox, sync, draft, enqueue_attempt
from mino_scout.server_comm.protocol import ScriptRun


def run():
    with tempfile.TemporaryDirectory(prefix='mino-defects-') as temp:
        root = Path(temp)
        os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'config')
        from environment_fixture import authenticate
        authenticate('owner')
        state = {provider: {'creates': 0, 'comments': [], 'attachments': [], 'fingerprint': '', 'fault': ''} for provider in ('jira', 'meego')}
        requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def reply(self, value, status=200):
                data = json.dumps(value).encode()
                self.send_response(status); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def do_GET(self):
                requests.append(('GET', self.path))
                if self.path == '/api':
                    return self.reply({'id': 42})
                if self.path.startswith('/rest/api/3/issue/X-1/comment'):
                    comments = state['jira']['comments']
                    return self.reply({'comments': [{'body': item} for item in comments], 'total': len(comments)})
                if self.path.startswith('/rest/api/3/issue/X-1'):
                    return self.reply({'fields': {'attachment': [{'filename': name} for name in state['jira']['attachments']]}})
                if self.path.startswith('/open_api/X/work_item/bug/1/comments'):
                    return self.reply({'err_code': 0, 'data': [{'content': item} for item in state['meego']['comments']]})
                self.reply({}, 404)
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                requests.append(('POST', self.path))
                is_jira = self.path.startswith('/rest/')
                provider = 'jira' if is_jira else 'meego'
                item = state[provider]
                if self.path == '/open_api/authen/plugin_token':
                    return self.reply({'err_code': 0, 'data': {'token': 'fixture-plugin-token'}})
                if self.path.endswith('/attachments') or self.path.endswith('/file/upload'):
                    assert b'filename="mino-evidence-' in raw and b'PK' in raw
                    name = raw.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
                    item['attachments'].append(name)
                    assert is_jira and self.headers.get('X-Atlassian-Token') == 'no-check' or not is_jira and b'file-field' in raw
                    value = [{'id': 'file1'}] if is_jira else {'err_code': 0}
                    if item['fault'] == 'attachment':
                        item['fault'] = ''; return self.reply({}, 500)
                    return self.reply(value)
                body = json.loads(raw)
                if self.path == '/rest/api/3/search/jql':
                    if item['fault'] == 'rate':
                        item['fault'] = ''; self.send_response(429); self.send_header('Retry-After', '5'); self.send_header('Content-Length', '0'); self.end_headers(); return
                    return self.reply({'issues': [{'key': 'X-1'}] if item['creates'] else []})
                if self.path.endswith('/filter'):
                    return self.reply({'err_code': 0, 'data': [{'id': 1, 'name': item['fingerprint']}] if item['creates'] else []})
                if self.path == '/rest/api/3/issue' or self.path.endswith('/work_item/create'):
                    if not is_jira:
                        fields = {row['field_key']: row['field_value'] for row in body['field_value_pairs']}
                        assert fields['priority'] == 2 and fields['owners'] == ['fixture-user']
                    item['creates'] += 1
                    item['fingerprint'] = body.get('name', '')
                    if item['fault'] == 'create':
                        item['fault'] = ''; return self.reply({}, 500)
                    return self.reply({'key': 'X-1'} if is_jira else {'err_code': 0, 'data': 1}, 201 if is_jira else 200)
                if self.path.endswith('/comment') or self.path.endswith('/comment/create'):
                    item['comments'].append(body.get('body') if is_jira else body['content'])
                    if item['fault'] == 'comment':
                        item['fault'] = ''; return self.reply({}, 500)
                    return self.reply({'id': '1'} if is_jira else {'err_code': 0}, 201 if is_jira else 200)
                if self.path.endswith('/bug/query'):
                    return self.reply({'err_code': 0, 'data': [{'id': 1, 'fields': [{'field_key': 'file-field',
                        'field_value': [{'name': name, 'url': 'fixture'} for name in item['attachments']]}]}]})
                self.reply({}, 404)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        profiles = {'jira': {'provider': 'jira', 'base_url': base, 'project_key': 'X', 'enabled': True,
                            'username': 'fixture-user', 'token': 'fixture-jira-secret', 'issue_type': 'Bug'},
                    'meego': {'provider': 'meego', 'base_url': base, 'project_key': 'X', 'enabled': True,
                             'plugin_id': 'fixture-plugin', 'plugin_secret': 'fixture-meego-secret', 'user_key': 'fixture-user',
                             'work_item_type': 'bug', 'template_id': 1, 'attachment_field': 'file-field', 'fields': {'priority': 2, 'owners': ['fixture-user']}}}
        TestingSettings('owner').update({'defect_profiles': profiles})
        store = RecordStore(root / 'records')
        repo = root / 'repo'; repo.mkdir(); (repo / 'config.yaml').write_text('apps: {}\n')
        (repo / 'C1.py').write_text('def run(case): pass\n')
        def failed(attempt, **overrides):
            payload = ScriptRun(run_id='run1', task_id='run1', attempt_id=attempt, session_id=attempt,
                                case_id='C1', sn='web:smoke', platform='web', repo_url='', owner_user_id='owner', script_path='C1.py')
            payload.device_hint = {'app_id': 'app1', 'app_key': 'WEB', 'env': 'test'}
            store.create('run1', attempt, {**vars(payload), 'node_id': 'node1'}, attempt)
            store.start('run1', attempt)
            case = Case(SimpleNamespace(node_id='node1', _recording=Recorder(store, 'run1', attempt)), payload, repo,
                        deadline=time.monotonic() + 20, stop=None, debug_source='def run(case): pass')
            response = case.api.get(base + '/api')
            try:
                response.expect.json_field('id', 43)
            except ScriptAbort:
                pass
            else:
                raise AssertionError('real HTTP assertion did not fail')
            store.artifact('run1', attempt, b'{"network":"redacted fixture evidence"}', 'application/json')
            store.update_metadata('run1', attempt, {'run_purpose': 'regression', **overrides})
            store.finish('run1', attempt, {'status': 'fail', 'reason_code': 'assertion_failed', 'summary': 'API mismatch', 'execution_started': 'yes'})
        try:
            # Finish automatically enqueues both providers, independently of report rendering.
            state['jira']['fault'] = state['meego']['fault'] = 'create'
            failed('attempt1')
            outbox = DefectOutbox('owner')
            assert len(outbox.list('run1')) == 2
            outbox.flush(profiles)
            assert all(item['state'] == 'unknown' for item in outbox.list('run1'))
            # Reconciliation recovers commits despite a lost create response.
            outbox.flush(profiles)
            assert all(item['state'] == 'synced' for item in outbox.list('run1'))
            assert all(item['creates'] == 1 for item in state.values())
            assert all(len(item['comments']) == len(item['attachments']) == 1 for item in state.values())
            for fault in ('comment', 'attachment'):
                for item in state.values(): item['fault'] = fault
                failed('attempt-' + fault)
                outbox.flush(profiles)
                assert any(item['state'] == fault + '_unknown' for item in outbox.list('run1'))
                outbox.flush(profiles)
                assert all(item['state'] == 'synced' for item in outbox.list('run1'))
            sync(store, 'owner', 'run1')
            assert all(item['creates'] == 1 and len(item['comments']) == len(item['attachments']) == 3 for item in state.values())
            # Authoring, preparation, infrastructure and another owner's profiles never publish.
            failed('authoring', run_purpose='authoring')
            failed('prepare', source_context={'purpose': 'prepare'})
            failed('other-owner', testing_owner_user_id='another-owner')
            assert len(outbox.list('run1')) == 6
            assert draft(store, 'run1', 'authoring') is None and draft(store, 'run1', 'prepare') is None
            # Uncertain writes must survive failing read reconciliation and profile edits.
            with outbox.db() as db:
                sample = dict(db.execute('SELECT * FROM jobs LIMIT 1').fetchone())
                db.execute('UPDATE jobs SET state="unknown",issue="",checked_at=0 WHERE id=?', (sample['id'],))
            original = profiles['jira']['base_url']; profiles['jira']['base_url'] = 'http://127.0.0.1:1'
            outbox.flush(profiles)
            profiles['jira']['base_url'] = original
            # Simulate missing search evidence; it cannot authorize another create.
            old = state[sample['profile']]['creates']; state[sample['profile']]['creates'] = 0
            outbox.flush(profiles)
            assert next(row for row in outbox.list('run1') if row['id'] == sample['id'])['state'] == 'unknown'
            state[sample['profile']]['creates'] = old
            outbox.flush(profiles)
            assert all(item['creates'] == 1 for item in state.values())
            # Throttling persists across a new outbox instance, without another HTTP request.
            with outbox.db() as db:
                job = dict(db.execute('SELECT * FROM jobs WHERE profile="jira" LIMIT 1').fetchone())
                db.execute('UPDATE jobs SET state="pending",issue="",next_at=0 WHERE id=?', (job['id'],))
            state['jira']['fault'] = 'rate'
            outbox.flush(profiles)
            with outbox.db() as db: assert db.execute('SELECT next_at FROM jobs WHERE id=?',(job['id'],)).fetchone()[0] > time.time()
            calls = len(requests)
            DefectOutbox('owner').flush(profiles)
            assert len(requests) == calls
            with outbox.db() as db: db.execute('UPDATE jobs SET state="unknown",next_at=0 WHERE id=?',(job['id'],))
            # Both processes run the actual Scout authenticated outbox daemon; no manual sync RPC.
            command = [sys.executable, str(Path(__file__).with_name('check_defect_daemon.py')), '--records', str(root/'records'),
                       '--task', 'run1', '--owner', 'owner', '--count', '6']
            for _ in range(2): subprocess.run(command, check=True, timeout=25, capture_output=True)
            assert all(item['creates'] == 1 and len(item['comments']) == len(item['attachments']) == 3 for item in state.values())
            assert not list(repo.rglob('*.zip'))
            public = json.dumps(TestingSettings('owner').public())
            assert 'fixture-jira-secret' not in public and 'fixture-meego-secret' not in public
            assert 'fixture-jira-secret' not in outbox.path.read_bytes().decode(errors='ignore')
            print(json.dumps({'ok': True, 'providers': ['jira', 'meego'], 'created_issues': 2, 'evidence_attachments': 6,
                'checks': ['sealed_real_http_assertion', 'automatic_enqueue', 'lost_create_receipt', 'lost_comment_receipt',
                           'lost_attachment_receipt', 'idempotency', 'preparation_exclusion', 'authoring_exclusion',
                           'credential_owner_isolation', 'uncertain_create_no_replay', 'local_evidence', 'credential_redaction', '429_retry_after_persistence', 'authenticated_daemon_restart', 'meego_typed_field_values']}))
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__ == '__main__':
    run()
