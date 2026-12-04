"""Authenticated-owner local testing configuration; secrets never enter run metadata."""
from __future__ import annotations
import hashlib
import json
import os
import uuid
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit


class TestingSettings:
    def __init__(self, owner, *, root=None):
        from mino_scout.config import config_dir
        if not isinstance(owner, str) or not owner:
            raise PermissionError('testing_owner_required')
        from mino_scout.runtime.storage_scope import storage_key
        key = hashlib.sha256(owner.encode()).hexdigest() if root is not None else storage_key(owner)
        self.root = Path(root or config_dir() / 'testing') / key
        self.path = self.root / 'settings.json'

    def get(self):
        if not self.path.exists():
            return {'api_profiles': {}, 'defect_profiles': {}, 'report': {}}
        if self.path.is_symlink():
            raise ValueError('testing_settings_path_invalid')
        return json.loads(self.path.read_text(encoding='utf-8'))

    @contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.root / 'settings.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'r+b') as handle:
            if not handle.read(1):
                handle.write(b'0')
                handle.flush()
            deadline = time.monotonic() + 10
            while True:
                handle.seek(0)
                try:
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('testing_settings_busy') from None
                    time.sleep(0.025)
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def update(self, patch):
        with self.locked():
            return self._update(patch)

    def _update(self, patch):
        if not isinstance(patch, dict) or set(patch) - {'api_profiles', 'defect_profiles', 'report'}:
            raise ValueError('testing_settings_invalid')
        value = deepcopy(self.get())
        for group, changes in patch.items():
            if not isinstance(changes, dict):
                raise ValueError('testing_settings_invalid')
            if group == 'report':
                value[group].update(changes)
                continue
            for name, delta in changes.items():
                if delta is None:
                    value[group].pop(name, None)
                    continue
                if not isinstance(delta, dict):
                    raise ValueError('testing_profile_patch_invalid')
                old = value[group].get(name, {})
                merged = {**old, **delta}
                if group == 'api_profiles' and 'auth' in delta:
                    auth = delta['auth']
                    if auth is None or auth == {}:
                        merged.pop('auth', None)
                    elif isinstance(auth, dict):
                        previous = old.get('auth', {})
                        if auth.get('type', previous.get('type')) != previous.get('type'):
                            previous = {}
                        merged['auth'] = {**previous, **{k: v for k, v in auth.items() if k not in {'token', 'password'} or v != ''}}
                    else:
                        raise ValueError('api_profile_auth_invalid')
                if group == 'defect_profiles':
                    if delta.get('provider', old.get('provider')) != old.get('provider'):
                        merged = dict(delta)
                    for secret in ('token', 'plugin_secret'):
                        if delta.get(secret) == '' and secret in old:
                            merged[secret] = old[secret]
                value[group][name] = merged
        if not isinstance(value['api_profiles'], dict) or len(value['api_profiles']) > 50:
            raise ValueError('api_profiles_invalid')
        for name, profile in value['api_profiles'].items():
            if not isinstance(name, str) or not name or len(name) > 100 or not isinstance(profile, dict) or set(profile) - {'base_url', 'headers', 'auth'}:
                raise ValueError('api_profile_invalid')
            parsed = urlsplit(profile.get('base_url', ''))
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError('api_profile_url_invalid')
            headers = profile.get('headers', {})
            if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not k or any(ch in k + v for ch in ('\r', '\n', '\x00')) for k, v in headers.items()):
                raise ValueError('api_profile_headers_invalid')
            auth = profile.get('auth', {})
            if not isinstance(auth, dict) or (auth and auth.get('type') not in {'bearer', 'basic'}):
                raise ValueError('api_profile_auth_invalid')
            if auth.get('type') == 'bearer' and (set(auth) != {'type', 'token'} or not isinstance(auth['token'], str) or not auth['token']):
                raise ValueError('api_profile_auth_invalid')
            if auth.get('type') == 'basic' and (set(auth) != {'type', 'username', 'password'} or not all(isinstance(auth.get(k), str) and auth[k] for k in ('username', 'password'))):
                raise ValueError('api_profile_auth_invalid')
        if not isinstance(value['defect_profiles'], dict) or not isinstance(value['report'], dict):
            raise ValueError('testing_settings_invalid')
        from mino_scout.runtime.defect_writeback import validate_profiles
        # Only explicit connection patches must pass the current execution contract.
        # Unchanged historical Meego profiles remain readable during unrelated saves.
        validate_profiles({name: value['defect_profiles'][name]
                           for name, delta in patch.get('defect_profiles', {}).items() if delta is not None})
        validate_profiles(value['defect_profiles'], allow_legacy_meego=True)
        if set(value['report']) - {'command', 'history_limit'}:
            raise ValueError('report_settings_invalid')
        history_limit = value['report'].get('history_limit', 20)
        if type(history_limit) is not int or not 1 <= history_limit <= 100:
            raise ValueError('report_history_limit_invalid')
        command = value['report'].get('command')
        if command is not None and (not isinstance(command, list) or not 1 <= len(command) <= 8 or any(not isinstance(item, str) or not item or len(item) > 4096 or '\n' in item for item in command)):
            raise ValueError('report_command_invalid')
        raw = json.dumps(value, ensure_ascii=False).encode()
        if len(raw) > 65536:
            raise ValueError('testing_settings_too_large')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_name('settings.' + uuid.uuid4().hex + '.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        return self._public(value)

    def public(self):
        return self._public(self.get())

    @staticmethod
    def _public(value):
        safe_defect = {'provider', 'base_url', 'project_key', 'enabled', 'issue_type', 'username',
                       'plugin_id', 'user_key', 'work_item_type', 'template_id',
                       'description_field', 'attachment_field', 'browse_url'}
        return {
            'api_profiles': [
                {'name': name, 'base_url': item['base_url'],
                 'auth_type': item.get('auth', {}).get('type', 'none'),
                 'username': item.get('auth', {}).get('username', ''),
                 'saved_secrets': [key for key in ('token', 'password') if item.get('auth', {}).get(key)],
                 'saved_header_names': list(item.get('headers', {}))}
                for name, item in value['api_profiles'].items()],
            'defect_profiles': [
                {'name': name, **{key: val for key, val in profile.items() if key in safe_defect},
                 'saved_secrets': [key for key in ('token', 'plugin_secret') if profile.get(key)],
                 'saved_field_names': list(profile.get('fields', {})),
                 **({'execution_mode': 'agent_native', 'reason_code': 'defect_agent_native_required'}
                    if profile.get('provider') == 'meego' else {})}
                for name, profile in value['defect_profiles'].items()],
            'report': value['report'],
        }
