"""Connection credentials and storage scopes in isolated directories, without devices."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reject(action):
    try:
        action()
    except (ValueError, PermissionError):
        return
    raise AssertionError('unverified origin was accepted')


def main():
    with tempfile.TemporaryDirectory(prefix='scout-environment-boundaries-') as folder:
        root = Path(folder).resolve()
        with patch.dict(os.environ, {'MINO_SCOUT_HOME': str(root / 'production'),
                                    'MINO_SCOUT_DEV_HOME': str(root / 'development')}):
            from mino_scout import config
            from mino_scout.runtime.testing_settings import TestingSettings
            from mino_scout.runtime.asset_cache import AssetCache
            from mino_scout.runtime.storage_scope import binding, manager_scope, storage_key
            with patch.object(sys, 'frozen', True, create=True):
                reject(lambda: config.resolve_runtime(config={}))
                for target in ('http://mino.local:50104', 'https://localhost', 'https://10.0.0.1',
                               'https://[::1]', 'https://nexus.example.invalid:50101',
                               'https://nexus.example.invalid/mcp', 'https://user:secret@nexus.example.invalid'):
                    reject(lambda target=target: config.resolve_runtime(nexus=target, config={}))
                cfg = {'nexus_url': 'https://old.example.invalid', 'token': 'synthetic-token'}
                reject(lambda: config.resolve_runtime(nexus='https://new.example.invalid', config=cfg))
                ws, tok = config.resolve_runtime(config={**cfg, 'nexus_url': 'https://old.example.invalid:8443'})
                assert ws == 'wss://old.example.invalid/node' and tok == 'synthetic-token'
                reject(lambda: config.resolve_runtime(config={**cfg, 'pending_install_token': 'synthetic-pending'}))
                config.save_config({**cfg, 'token_nexus_url': cfg['nexus_url'], 'pending_install_token': 'old',
                    'pending_nexus_url': cfg['nexus_url'], 'authenticated_owner_user_id': 'owner',
                    'authenticated_nexus_origin': cfg['nexus_url'], 'scout_id': 'old-id'})
                config.set_nexus_url('https://new.example.invalid')
                changed = config.load_config()
                assert changed['nexus_url'] == 'https://new.example.invalid'
                assert not any(key in changed for key in ('token', 'pending_install_token', 'authenticated_owner_user_id', 'scout_id'))
                reject(lambda: TestingSettings('owner'))
                config.save_config({'nexus_url': 'https://old.example.invalid',
                    'authenticated_owner_user_id': 'owner', 'authenticated_nexus_origin': 'https://old.example.invalid'})
                first = TestingSettings('owner')
                first.update({'api_profiles': {'service': {'base_url': 'https://api-old.example.invalid'}}})
                old_assets = AssetCache('owner').root
                reject(lambda: TestingSettings('other-owner'))
                config.save_config({'nexus_url': 'https://new.example.invalid',
                    'authenticated_owner_user_id': 'owner', 'authenticated_nexus_origin': 'https://new.example.invalid'})
                second = TestingSettings('owner')
                assert first.path != second.path and second.get()['api_profiles'] == {}
                assert old_assets != AssetCache('owner').root
                assert first.get()['api_profiles']['service']['base_url'] == 'https://api-old.example.invalid'
                class Manager:
                    owner = 'owner'
                    origin = 'https://old.example.invalid'
                    @manager_scope
                    def path(self):
                        return TestingSettings(self.owner).path
                with ThreadPoolExecutor(max_workers=1) as pool:
                    assert pool.submit(Manager().path).result() == first.path
                with binding('https://old.example.invalid', 'owner'):
                    assert TestingSettings('owner').path == first.path
                    reject(lambda: storage_key('another-owner'))
                assert config.config_dir().is_relative_to(root)
            assert config.resolve_runtime(config={})[0] == 'ws://127.0.0.1:50101/node'
            reject(lambda: config.resolve_runtime(nexus='https://nexus.example.invalid', config={}))
    print('PASS: explicit production origin, credential binding, legacy URL normalization, scoped settings/assets, thread capture, isolated development')


if __name__ == '__main__':
    main()
