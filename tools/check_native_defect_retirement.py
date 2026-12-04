"""Offline retirement smoke: temporary owner storage, denied I/O, mock-only Jira."""
from __future__ import annotations

import ast
from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import urllib.request
import zipfile

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def rejected(call, code):
    try:
        call()
    except ValueError as exc:
        require(str(exc) == code, f'unexpected rejection: {exc}')
    else:
        raise AssertionError(f'missing rejection: {code}')


def rows(outbox):
    with outbox.db() as db:
        return {row['id']: dict(row) for row in db.execute('SELECT * FROM jobs')}


def preserved(outbox, original):
    current = rows(outbox)
    for key, value in original.items():
        excluded = {'checked_at'} if key == 'orphan' else set()
        require({k: v for k, v in current[key].items() if k not in excluded} ==
                {k: v for k, v in value.items() if k not in excluded}, 'legacy job facts changed')


def run():
    import httpx

    checks = []
    forbidden = []
    databases = []
    mock_requests = []
    real_connect = sqlite3.connect
    real_client = httpx.Client

    def deny(*args, **kwargs):
        forbidden.append('network/provider/subprocess')
        raise AssertionError('external I/O is forbidden in this smoke')

    with tempfile.TemporaryDirectory(prefix='scout-native-retirement-') as temporary, ExitStack() as guards:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        guards.enter_context(patch.dict(os.environ, {
            'HOME': str(home), 'USERPROFILE': str(home), 'APPDATA': str(home / 'appdata'),
            'MINO_SCOUT_DEV_HOME': str(root / 'config'), 'MINO_SCOUT_HOME': str(root / 'production'),
        }))

        def isolated_db(database, *args, **kwargs):
            path = Path(database).resolve()
            require(path.is_relative_to(root), 'SQLite attempted to access non-fixture storage')
            databases.append(str(path.relative_to(root)))
            return real_connect(database, *args, **kwargs)

        guards.enter_context(patch('sqlite3.connect', isolated_db))
        for target in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.create_connection',
                       'socket.getaddrinfo', 'urllib.request.urlopen', 'subprocess.Popen',
                       'httpx.Client', 'httpx.AsyncClient', 'httpx.request',
                       'httpx.HTTPTransport.handle_request', 'httpx.AsyncHTTPTransport.handle_async_request'):
            guards.enter_context(patch(target, deny))

        from mino_scout.config import config_dir, save_config
        from mino_scout.runtime import defect_writeback as defects
        from mino_scout.runtime.records import RecordStore
        from mino_scout.runtime.testing_settings import TestingSettings
        from mino_scout.server_comm.script_records import ScriptRecords
        from mino_scout.plugins import state, secret_store, service
        from mino_scout.plugins.install import install, remove, PluginInstallError
        from mino_scout.schemas import PlanEvent
        from mino_scout.runtime.asset_cache import AssetCache
        from mino_scout.runtime.storage_scope import binding

        require(config_dir() == root / 'config', 'Scout did not select the temporary root')
        origin, owner = 'https://nexus.fixture.invalid', 'fixture-owner'
        save_config({'nexus_url': origin, 'authenticated_nexus_origin': origin,
                     'authenticated_owner_user_id': owner, 'plugin_storage_version': 2,
                     'plugin_owner_user_id': owner, 'plugin_owner_nexus': origin})
        settings = TestingSettings(owner)
        meego = {'provider': 'meego', 'base_url': 'https://meego.fixture.invalid', 'project_key': 'LEGACY',
                 'enabled': True, 'plugin_id': 'fixture-plugin', 'plugin_secret': 'fixture-meego-secret',
                 'user_key': 'fixture-user', 'work_item_type': 'bug', 'template_id': 1,
                 'attachment_field': 'files', 'fields': {'priority': 2, 'owners': ['fixture-user']}}
        jira = {'provider': 'jira', 'base_url': 'https://jira.fixture.invalid', 'project_key': 'FIX',
                'enabled': False, 'username': 'fixture-user', 'token': 'fixture-jira-secret', 'issue_type': 'Bug'}
        profiles = {'old-meego': meego, 'disabled-meego': {**meego, 'enabled': False},
                    'incomplete-meego': {'provider': 'meego', 'plugin_secret': 'fixture-old-secret',
                                         'future_option': {'preserve': True}}, 'jira': jira}
        settings.root.mkdir(parents=True)
        settings.path.write_text(json.dumps({'api_profiles': {}, 'defect_profiles': profiles, 'report': {}}))
        original = settings.path.read_bytes()
        require(settings.get()['defect_profiles'] == profiles, 'historical settings changed on read')
        public = settings.public()
        require(settings.path.read_bytes() == original, 'public projection rewrote legacy settings')
        require('fixture-meego-secret' not in json.dumps(public), 'legacy secret leaked')
        require(all(item['execution_mode'] == 'agent_native' for item in public['defect_profiles']
                    if item['provider'] == 'meego'), 'native guidance missing')
        for change in ({'new': meego}, {'new': {'provider': 'meego'}}, {'old-meego': {}},
                       {'old-meego': {'enabled': False}}, {'old-meego': {'plugin_secret': ''}},
                       {'jira': {'provider': 'meego'}}):
            rejected(lambda change=change: settings.update({'defect_profiles': change}), defects._NATIVE_REQUIRED)
            require(settings.path.read_bytes() == original, 'rejected save changed credentials/settings')
        settings.update({'report': {'history_limit': 21},
                         'api_profiles': {'fixture': {'base_url': 'https://api.fixture.invalid'}},
                         'defect_profiles': {'jira': {'token': ''}}})
        require(settings.get()['defect_profiles'] == profiles, 'unrelated save changed legacy profiles/Jira secret')
        with binding(origin, 'other-owner'):
            require(TestingSettings('other-owner').get()['defect_profiles'] == {}, 'owner isolation failed')
        rejected(lambda: defects.validate_profiles({'legacy': meego}), defects._NATIVE_REQUIRED)
        defects.validate_profiles(profiles, allow_legacy_meego=True)
        require(set(defects._PROVIDERS) == {'jira'}, 'retired executor still registered')
        require(not hasattr(defects, 'Meego') and not hasattr(defects, '_meego_page_end'), 'executor/helper survived')
        checks.append('legacy_load_redaction_unrelated_save_and_new_connection_rejection')

        state.save_state({'items': {'cli:meego': {'plugin_id': 'fixture-plugin', 'has_plugin_secret': True,
                                                  'unknown_state': {'keep': True}}}})
        account = secret_store.account_name('fixture-node', 'cli', 'meego', 'plugin_secret')
        secret_store.put_secret(account, 'fixture-plugin-secret')
        state_before = state.state_path().read_bytes()
        require(state.plain_value('cli', 'meego', 'plugin_id') == 'fixture-plugin', 'legacy plugin state unreadable')
        require(state.secret_value('fixture-node', 'cli', 'meego', 'plugin_secret') == 'fixture-plugin-secret',
                'legacy plugin credentials unreadable')
        require(not state.configured('fixture-node', 'cli', 'meego'), 'retired plugin executable')
        require(state.release_installed_import_blocks() == [], 'retired plugin was reactivated')
        for operation in (install, remove):
            try:
                operation('fixture-node', 'cli', 'meego')
            except PluginInstallError as exc:
                require('integration_agent_native' in str(exc), 'plugin operation lacked native guidance')
            else:
                raise AssertionError('retired plugin operation accepted')
        require(state.state_path().read_bytes() == state_before, 'legacy plugin state rewritten')
        with patch.object(service, '_event', lambda request: PlanEvent(seq=0, capability_id=request.capability_id)):
            for capability in ('plugin.meego.query', 'plugin.meego.create', 'plugin.meego.update', 'plugin.meego.upload'):
                result = service.handle_plugin_cap(SimpleNamespace(_plugins_ready=True, node_id='fixture-node'),
                    SimpleNamespace(params={}, capability_id=capability), capability)
                require('integration_agent_native' in result.summary, 'legacy plugin execution did not require native')
        checks.append('legacy_plugin_state_and_private_credentials_preserved')

        store = RecordStore(root / 'records')
        task = 'fixture-task'

        def failed(attempt, **overrides):
            metadata = {'owner_user_id': owner, 'session_id': 'fixture-session', 'case_id': 'FIX-CASE',
                        'node_id': 'fixture-node', 'platform': 'web', 'run_purpose': 'regression',
                        'execution_unit_id': 'unit-' + attempt, 'source_hash': 'a' * 64,
                        'source_snapshot': {'steps': ['fixture-only step'], 'preconditions': []},
                        'environment': {'project_id': 'fixture-project', 'app_id': 'fixture-app', 'env': 'test'},
                        **overrides}
            store.create(task, attempt, metadata, attempt)
            store.start(task, attempt)
            store.append(task, attempt, 'assertion/result', {'status': 'fail', 'assertion_kind': 'business',
                         'observation_id': 'fixture-observation', 'checker': 'fixture-checker',
                         'expected': 'fixture-expected', 'actual': 'fixture-actual', 'source_ref': 'fixture-source'})
            store.artifact(task, attempt, b'fixture evidence', 'application/json')
            store.finish(task, attempt, {'status': 'fail', 'reason_code': 'assertion_failed',
                                        'summary': 'fixture failure', 'execution_started': 'yes'})

        failed('initial')
        require(defects.draft(store, task, 'initial') is not None, 'fixture lacks a publishable draft')
        outbox = defects.DefectOutbox(owner)
        require(not rows(outbox), 'Meego auto-enqueued on record finish')
        defects.recover_outbox(store, owner)
        require(not rows(outbox), 'Meego enqueued during recovery')
        require(not defects.sync(store, owner, task, coordinate=deny)['items'], 'Meego sync auto-enqueued')
        checks.append('finish_recover_sync_do_not_enqueue_meego')

        # Seed the old schema, including unknown phases and future retry deadlines.
        outbox.path.unlink()
        with sqlite3.connect(outbox.path) as db:
            db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, profile TEXT NOT NULL, draft TEXT NOT NULL, '
                       'state TEXT NOT NULL, issue TEXT NOT NULL DEFAULT "", link TEXT NOT NULL DEFAULT "", '
                       'reason TEXT NOT NULL DEFAULT "", destination TEXT NOT NULL DEFAULT "", '
                       'evidence TEXT NOT NULL DEFAULT "", evidence_sha TEXT NOT NULL DEFAULT "", '
                       'checked_at REAL NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0)')
            evidence = outbox.root / 'legacy-evidence.zip'
            with zipfile.ZipFile(evidence, 'w') as archive:
                archive.writestr('legacy.json', '{"preserve":true}')
            evidence_before = evidence.read_bytes()
            phases = ('pending', 'creating', 'unknown', 'commenting', 'comment_unknown', 'attaching',
                      'attachment_unknown', 'synced', 'failed', 'future_unknown_state')
            for name in ('old-meego', 'disabled-meego', 'incomplete-meego'):
                for index, phase in enumerate(phases):
                    value = {'task_id': task, 'attempt_id': 'initial', 'case_id': 'FIX-CASE',
                             'occurrence': name + ':' + phase}
                    db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                               (name + ':' + phase, name, json.dumps(value), phase, '' if index % 2 else 'legacy-42',
                                'https://receipt.fixture.invalid/42', 'legacy-write-unknown', 'old-destination',
                                evidence.name, hashlib.sha256(evidence_before).hexdigest(), 12.5, time.time() + 86400))
            orphan = {'task_id': task, 'attempt_id': 'initial', 'case_id': 'FIX-CASE'}
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('orphan', 'missing-profile', json.dumps(orphan), 'unknown', 'legacy-99', '',
                        'original-unknown', '', evidence.name, 'unverified-old-hash', 2.5, 0))
        outbox = defects.DefectOutbox(owner)
        before = rows(outbox)
        # Status is native-required even before the daemon's first retirement pass.
        reader = SimpleNamespace(owner=owner, origin=origin, store=store)
        reader._owner = lambda supplied: require(supplied == owner, 'RPC owner mismatch')
        reader._resolve = lambda params: (task, 'initial')
        status = ScriptRecords.read(reader, 'defect.status', {'owner_user_id': owner})
        require(sum(item['state'] == 'native_required' for item in status['items']) == 30, 'RPC status hid retirement')
        outbox.flush(profiles, limit=1, coordinate=deny, stop=lambda: True)
        retired = rows(outbox)
        for key, old in before.items():
            require({k: v for k, v in retired[key].items() if k != 'retirement_reason'} ==
                    {k: v for k, v in old.items() if k != 'retirement_reason'}, 'retirement erased original facts')
            require(retired[key]['retirement_reason'] == ('' if key == 'orphan' else defects._NATIVE_REQUIRED),
                    'disabled/future/batch retirement missing')
        require(evidence.read_bytes() == evidence_before, 'legacy evidence changed')
        for _ in range(2):
            defects.DefectOutbox(owner).flush(profiles, coordinate=deny)
            result = defects.sync(store, owner, task, coordinate=deny)
            require(sum(item['state'] == 'native_required' for item in result['items']) == 30, 'sync faked synced/failed')
            preserved(outbox, retired)
        checks.append('old_schema_native_projection_preserves_all_states_issue_reason_evidence_and_retry')

        # Run the actual authenticated postrun daemon twice, without external callbacks.
        original_flush = defects.DefectOutbox.flush
        for _ in range(2):
            completed = threading.Event()

            def observed_flush(self, *args, **kwargs):
                original_flush(self, *args, **kwargs)
                completed.set()

            with patch.object(defects.DefectOutbox, 'flush', observed_flush):
                manager = ScriptRecords(SimpleNamespace(nexus_call=deny), store, owner, 'fixture-profile', origin=origin)
                try:
                    require(completed.wait(5), 'postrun daemon did not finish a retirement pass')
                    require(len(manager.read('defect.status', {'owner_user_id': owner, 'task_id': task,
                            'attempt_id': 'initial'})['items']) == 31, 'daemon/RPC lost legacy jobs')
                finally:
                    manager.close()
                    manager._postrun_worker.join(5)
                    require(not manager._postrun_worker.is_alive(), 'postrun daemon failed to stop')
        preserved(outbox, retired)
        require(not list((AssetCache(owner).root / 'postrun').glob('*.json')), 'retirement broke postrun/startup')
        checks.append('authenticated_postrun_daemon_restart_no_http_or_coordination')

        # Retirement stays latched when a profile is deleted or its name becomes Jira.
        settings.update({'defect_profiles': {'old-meego': None, 'disabled-meego': jira}})
        defects.sync(store, owner, task, coordinate=deny)
        preserved(outbox, retired)
        require(all(item['state'] == 'native_required' for item in outbox.list(task)
                    if item['profile'] != 'missing-profile'), 'restart lost persistent retirement')
        checks.append('retirement_survives_profile_removal_or_jira_name_reuse')

        fixture = {'creates': 0, 'comments': [], 'attachments': [], 'fault': '', 'mode': ''}

        def transport(request):
            require(request.url.host == 'jira.fixture.invalid', 'mock received a non-Jira request')
            method, path = request.method, request.url.path
            mock_requests.append((method, path))
            if path == '/rest/api/3/search/jql':
                body = json.loads(request.content)
                if fixture['fault'] == 'rate':
                    fixture['fault'] = ''
                    return httpx.Response(429, headers={'Retry-After': '5'})
                if fixture['mode']:
                    if not body.get('nextPageToken'):
                        return httpx.Response(200, json={'issues': [{'key': 'FIX-1'}], 'nextPageToken': 'page2', 'isLast': False})
                    if fixture['mode'] == 'repeat':
                        return httpx.Response(200, json={'issues': [], 'nextPageToken': 'page2', 'isLast': False})
                    return httpx.Response(200, json={'issues': [{'key': 'FIX-2'}] if fixture['mode'] == 'duplicate' else [], 'isLast': True})
                return httpx.Response(200, json={'issues': [{'key': 'FIX-1'}] if fixture['creates'] else [], 'isLast': True})
            if path == '/rest/api/3/issue' and method == 'POST':
                fixture['creates'] += 1
                if fixture['fault'] == 'create':
                    fixture['fault'] = ''
                    return httpx.Response(500, json={})
                return httpx.Response(201, json={'key': 'FIX-1'})
            if path == '/rest/api/3/issue/FIX-1/comment':
                if method == 'GET':
                    return httpx.Response(200, json={'comments': [{'body': value} for value in fixture['comments']],
                                                      'total': len(fixture['comments'])})
                fixture['comments'].append(json.loads(request.content)['body'])
                if fixture['fault'] == 'comment':
                    fixture['fault'] = ''
                    return httpx.Response(500, json={})
                return httpx.Response(201, json={'id': 'fixture-comment'})
            if path == '/rest/api/3/issue/FIX-1' and method == 'GET':
                return httpx.Response(200, json={'fields': {'attachment': [{'filename': name} for name in fixture['attachments']]}})
            if path == '/rest/api/3/issue/FIX-1/attachments' and method == 'POST':
                require(request.headers['X-Atlassian-Token'] == 'no-check', 'Jira upload contract changed')
                body = request.read()
                require(b'PK' in body, 'Jira upload lacks evidence ZIP')
                fixture['attachments'].append(body.split(b'filename="', 1)[1].split(b'"', 1)[0].decode())
                if fixture['fault'] == 'attachment':
                    fixture['fault'] = ''
                    return httpx.Response(500, json={})
                return httpx.Response(200, json=[{'id': 'fixture-file'}])
            raise AssertionError(f'unexpected mock Jira route: {method} {path}')

        def mock_client(*args, **kwargs):
            require(not args and kwargs['base_url'] == jira['base_url'], 'unexpected provider client')
            return real_client(**kwargs, transport=httpx.MockTransport(transport))

        task = 'fixture-jira-task'
        settings.update({'defect_profiles': {'jira': {'enabled': True}}})
        active = settings.get()['defect_profiles']
        with patch('httpx.Client', mock_client):
            fixture['fault'] = 'create'
            failed('jira-create')
            current = defects.DefectOutbox(owner)
            old_jira = next(row for row in rows(current).values() if row['profile'] == 'jira')
            current._update(old_jira['id'], provider='')
            current.flush(active)
            jira_items = lambda: [item for item in current.list(task) if item['profile'] == 'jira']
            require(bool(jira_items()), 'Jira did not auto-enqueue the fixture failure')
            require(jira_items()[0]['state'] == 'unknown', 'Jira uncertain create lost')
            current.flush(active)
            require(jira_items()[0]['state'] == 'synced', 'Jira reconciliation failed')
            for fault in ('comment', 'attachment'):
                fixture['fault'] = fault
                failed('jira-' + fault)
                current.flush(active)
                require(any(item['state'] == fault + '_unknown' for item in jira_items()), 'Jira uncertain phase lost')
                current.flush(active)
            count = len(mock_requests)
            defects.sync(store, owner, task)
            current.flush(active)
            require(len(mock_requests) == count, 'Jira replayed a completed occurrence')
            require(fixture['creates'] == 1 and len(fixture['comments']) == len(fixture['attachments']) == 3,
                    'Jira duplicate issue/comment/evidence')
            # Eligibility/owner checks still exclude non-regression records.
            for attempt, override in (('authoring', {'run_purpose': 'authoring'}),
                                      ('prepare', {'source_context': {'purpose': 'prepare'}}),
                                      ('other-owner', {'testing_owner_user_id': 'other-owner'})):
                failed(attempt, **override)
            require(len(jira_items()) == 3, 'Jira eligibility changed')
            failed('jira-rate')
            fixture['fault'] = 'rate'
            pending = next(row for row in rows(current).values() if row['profile'] == 'jira' and row['state'] == 'pending')
            current._update(pending['id'], issue='')
            current.flush(active)
            require(rows(current)[pending['id']]['next_at'] > time.time(), 'Jira 429 retry not persisted')
            count = len(mock_requests)
            defects.DefectOutbox(owner).flush(active)
            require(len(mock_requests) == count, 'Jira ignored retry deadline after restart')
            current._update(pending['id'], next_at=0)
            current.flush(active)
            provider = defects.Jira(active['jira'])
            try:
                fixture['mode'] = 'normal'
                require(provider.find({'fingerprint': 'b' * 64}) == 'FIX-1', 'Jira cursor pagination broke')
                for mode, code in (('duplicate', 'defect_duplicate_detected'), ('repeat', 'defect_search_incomplete')):
                    fixture['mode'] = mode
                    try:
                        provider.find({'fingerprint': 'b' * 64})
                    except defects.PublicationError as exc:
                        require(str(exc) == code, 'Jira pagination error changed')
                    else:
                        raise AssertionError('Jira accepted duplicate/incomplete pagination')
            finally:
                provider.close()
                fixture['mode'] = ''
            settings.update({'defect_profiles': {'jira': {'enabled': False}, 'disabled-meego': {'enabled': True}}})
            failed('jira-reused-name')
            reused = next(row for row in rows(current).values()
                          if row['profile'] == 'disabled-meego' and row['provider'] == 'jira')
            # A delayed daemon snapshot still calls this profile Meego.
            current.flush(profiles)
            require(rows(current)[reused['id']]['retirement_reason'] == '', 'stale config retired a new Jira job')
            projection = next(item for item in current.list(task, profiles=profiles) if item['id'] == reused['id'])
            require(projection['state'] == 'pending', 'stale config projected new Jira as native-required')
            current.flush(settings.get()['defect_profiles'])
            require(rows(current)[reused['id']]['state'] == 'synced', 'reused profile name blocked Jira publication')
        checks.append('jira_mock_create_comment_upload_unknown_reconciliation_idempotency_429_and_pagination')
        checks.append('stale_meego_profile_snapshot_does_not_retire_new_jira_jobs')
        after_jira = rows(outbox)
        require(all(after_jira[key] == value for key, value in retired.items() if key != 'orphan'),
                'Jira flush changed retired Meego facts')
        require(state.state_path().read_bytes() == state_before and
                state.secret_value('fixture-node', 'cli', 'meego', 'plugin_secret') == 'fixture-plugin-secret',
                'Jira/daemon touched legacy plugin credentials')
        require(not forbidden, 'forbidden external I/O was attempted (possibly swallowed by production)')
        for path in (REPO / 'mino_scout').rglob('*.py'):
            if path.name == 'protocol.py':
                continue
            source = path.read_text()
            ast.parse(source, filename=str(path))
            require('/open_api/authen/plugin_token' not in source and '_meego_page_end' not in source,
                    f'retired Meego execution path remains: {path}')
        checks.append('product_source_scan_no_meego_auth_executor_or_pagination_helper')
        print(json.dumps({'ok': True, 'real_http_requests': 0, 'external_io_attempts': len(forbidden),
                          'meego_provider_clients': 0, 'jira_mock_requests': len(mock_requests),
                          'legacy_jobs_preserved': 30, 'sqlite_roots': 'temporary_only',
                          'sqlite_connections': len(databases), 'checks': checks}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    run()
