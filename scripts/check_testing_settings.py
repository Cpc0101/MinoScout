"""Owner-local profile patches and concurrent atomic persistence in temporary homes."""
import json
import multiprocessing
import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.testing_settings import TestingSettings


def writer(root, name):
    TestingSettings('owner', root=root).update({'api_profiles': {name: {'base_url': 'https://api.example.com'}}})


def run():
    with tempfile.TemporaryDirectory(prefix='mino-settings-') as root:
        settings = TestingSettings('owner', root=root)
        settings.update({'api_profiles': {'first': {'base_url': 'https://api.example.com', 'headers': {'X-Api-Key': 'header-secret'},
            'auth': {'type': 'bearer', 'token': 'bearer-secret'}}}, 'defect_profiles': {
            'jira': {'provider': 'jira', 'base_url': 'https://jira.example.com', 'project_key': 'X', 'enabled': True,
                'username': 'user', 'token': 'jira-secret', 'issue_type': 'Bug', 'fields': {'private': 'field-secret'}}}})
        public = settings.update({'api_profiles': {'first': {'base_url': 'https://v2.example.com', 'auth': {'type': 'bearer', 'token': ''}}},
            'defect_profiles': {'jira': {'enabled': False, 'token': ''}}})
        assert settings.get()['api_profiles']['first']['auth']['token'] == 'bearer-secret'
        assert settings.get()['defect_profiles']['jira']['token'] == 'jira-secret'
        assert settings.get()['defect_profiles']['jira']['fields'] == {'private': 'field-secret'}
        assert not any(secret in json.dumps(public) for secret in ('bearer-secret', 'jira-secret', 'header-secret', 'field-secret'))
        assert public['api_profiles'][0]['saved_secrets'] == ['token']
        before = settings.path.read_bytes()
        for patch in ({'api_profiles': {'first': {'auth': {'type': 'basic'}}}},
                      {'api_profiles': {'first': {'headers': {'Bad\nKey': 'val'}}}},
                      {'defect_profiles': {'jira': {'provider': 'meego'}}}, {'api_profiles': []}):
            try:
                settings.update(patch)
            except ValueError:
                pass
            else:
                raise AssertionError('invalid patch accepted')
            assert settings.path.read_bytes() == before
        jobs = [multiprocessing.get_context('spawn').Process(target=writer, args=(root, 'concurrent-' + str(n))) for n in range(12)]
        for job in jobs: job.start()
        for job in jobs:
            job.join(20)
            assert job.exitcode == 0
        assert len(settings.get()['api_profiles']) == 13
        assert TestingSettings('other', root=root).get()['api_profiles'] == {}
        settings.update({'api_profiles': {'first': {'auth': None, 'headers': {}}}})
        assert settings.get()['api_profiles']['first'] == {'base_url': 'https://v2.example.com', 'headers': {}}
        settings.update({'api_profiles': {'first': None}, 'defect_profiles': {'jira': None}})
        assert 'first' not in settings.get()['api_profiles'] and settings.get()['defect_profiles'] == {}
        if os.name != 'nt': assert settings.path.stat().st_mode & 0o777 == 0o600
        print(json.dumps({'ok': True, 'checks': ['merge', 'blank_secret_preserved', 'explicit_auth_clear', 'profile_delete',
            'validation_atomic', 'public_redaction', 'owner_isolation', 'concurrent_process_updates', 'private_file_mode']}))


if __name__ == '__main__': run()
