"""Explicit local administrator replacement, independent of ordinary update history.

The caller runs from an external stable helper, never the installation being moved.
Only bin and this transaction's directory are written; resource records stay unknown.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from mino_scout.tools.update import fixed_update as fixed
from mino_scout.tools.update.install_plan import parse_layers_txt


class LocalRuntime:
    def __init__(self, home):
        self.home = home

    def status(self):
        from mino_scout.service import collect_status
        return collect_status()

    def stop(self, expected):
        import psutil
        pid = expected.get('pid')
        process = psutil.Process(pid)
        created = process.create_time()
        if self.status().get('pid') != pid:
            raise RuntimeError('process identity changed before interruption')
        process.terminate()
        try:
            process.wait(timeout=15)
        except psutil.TimeoutExpired:
            if process.create_time() != created:
                raise RuntimeError('process identity changed before forced interruption')
            process.kill()
            process.wait(timeout=15)
        if self.status().get('running'):
            raise RuntimeError('another process started before maintenance lock')

    @contextmanager
    def exclusive(self):
        from mino_scout.service import _RunLockHold
        lock = _RunLockHold()
        acquired, _ = lock.try_acquire(stale_wait_sec=1)
        if not acquired:
            raise RuntimeError('supervisor or another Scout owns the run lock')
        try:
            if self.status().get('running'):
                raise RuntimeError('a Scout process is still running')
            yield
        finally:
            lock.release()

    def start(self):
        exe = self.home / 'bin' / ('mino-scout.exe' if os.name == 'nt' else 'mino-scout')
        subprocess.run([str(exe), 'start'], env={**os.environ, 'MINO_SCOUT_HOME': str(self.home)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30, check=True)

    def verify(self, node, build, timeout, *, after):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.status()
            connection = status.get('connection') or {}
            if (status.get('running') is True and status.get('scout_id') == node
                    and (status.get('running_build') or {}).get('build_id') == build
                    and (status.get('running_build') or {}).get('dirty') is False
                    and connection.get('connected') is True and connection.get('registered') is True
                    and connection.get('last_registered_at', 0) >= after):
                return status
            time.sleep(.2)
        raise RuntimeError('loaded build and registered connection not verified')


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _identity(status, node, build):
    if (status.get('scout_id') != node or (status.get('running_build') or {}).get('build_id') != build
            or (status.get('running_build') or {}).get('dirty') is not False):
        raise RuntimeError('expected node/loaded clean build mismatch')


def stage(home, directory, manifest, archive, old_build, target):
    if (manifest.get('manifest_schema_version') != 1 or manifest.get('component') != 'scout'
            or manifest.get('build_id') != target
            or (manifest.get('compatibility', {}).get('schema') or {}).get('required') is not False):
        raise ValueError('fixed clean no-migration Scout manifest required')
    from mino_scout.tools.update.self_update import pick_manifest_item
    from mino_scout.server_comm.protocol import PROTOCOL_VERSION
    if (manifest.get('compatibility', {}).get('protocol') or {}).get('node') != PROTOCOL_VERSION:
        raise ValueError('node protocol mismatch')
    item = pick_manifest_item(manifest)
    app = item['layers']['app']
    if archive.stat().st_size != app['bytes'] or _digest(archive) != app['sha256']:
        raise ValueError('app artifact size or digest mismatch')
    current = home / 'bin'
    previous = fixed._checked_install(current, old_build)
    installed = parse_layers_txt((current / 'layers.txt').read_text()) or {}
    if (installed.get('runtime') != app['requires_runtime']
            or installed.get('browser') != app.get('requires_browser')):
        raise ValueError('app-only administrator replacement requires matching runtime/browser')
    payload = fixed.unpack(archive, directory / 'payload')
    incoming = parse_layers_txt((payload / 'layers.txt').read_text()) or {}
    if incoming.get('app') != app['key']:
        raise ValueError('artifact app layer differs from fixed manifest')
    candidate = directory / 'candidate-bin'
    shutil.copytree(current, candidate, symlinks=True)
    shutil.rmtree(candidate / 'app')
    shutil.copytree(payload / 'app', candidate / 'app', symlinks=False)
    (candidate / 'layers.txt').write_text(''.join(f'{k} {v}\n' for k, v in {**installed, 'app': app['key']}.items()))
    fixed._checked_install(candidate, target, manifest['source_commit'])
    # Manual no-migration restore of this exact backup is separate from manifest automatic_rollback.
    shutil.copytree(current, directory / 'verified-backup-bin', symlinks=True)
    fixed._checked_install(directory / 'verified-backup-bin', old_build, previous['source_commit'])
    return candidate


def replace(home, *, maintenance_id, original_operation_id, node_id, old_build, target_build,
            release_tag, manifest, archive, allow_interrupt, runtime=None, timeout=90):
    if allow_interrupt is not True:
        raise ValueError('administrator interruption authorization required')
    if not fixed.ID.fullmatch(maintenance_id) or not fixed.ID.fullmatch(original_operation_id):
        raise ValueError('maintenance and original operation identities required')
    home = Path(home)
    if home.is_symlink() or not home.is_dir() or Path(__file__).resolve().is_relative_to((home / 'bin').resolve()):
        raise ValueError('run from a stable external helper against a real installation')
    runtime = runtime or LocalRuntime(home)
    params = dict(original_operation_id=original_operation_id, node_id=node_id, old_build=old_build,
                  target_build=target_build, release_tag=release_tag, allow_interrupt=True)
    # Existing update helpers and administrator transactions share the installation lock.
    with fixed.lock():
        root = home / 'admin-maintenance'
        if root.is_symlink():
            raise ValueError('maintenance directory cannot be a symlink')
        root.mkdir(mode=0o700, exist_ok=True)
        directory = root / maintenance_id
        receipt = directory / 'receipt.json'
        if directory.is_symlink():
            raise ValueError('maintenance receipt directory cannot be a symlink')
        if directory.exists():
            data = json.loads(receipt.read_text())
            if data.get('params') != params:
                raise ValueError('maintenance identity already has different parameters')
            return data  # unknown/interrupted transactions are never implicitly rerun
        if fixed.active():
            raise RuntimeError('existing installation helper must be reconciled, not replaced')
        status = runtime.status()
        _identity(status, node_id, old_build)
        directory.mkdir(mode=0o700)
        data = {'params': params, 'state': 'preparing', 'created_at': time.time(), 'interrupted_outcomes_remain_unknown': True, 'original_history_modified': False,
                'automatic_rollback_declared': manifest.get('compatibility', {}).get('automatic_rollback') is True}
        def save(state, **fields):
            data.update(state=state, **fields)
            fixed.save(receipt, data)
        save('preparing')
        try:
            candidate = stage(home, directory, manifest, Path(archive), old_build, target_build)
        except Exception as exc:
            save('preparation_failed', error=type(exc).__name__ + ': ' + str(exc))
            return data
        save('prepared')
        # A fresh identity check precedes the first destructive action.
        _identity(runtime.status(), node_id, old_build)
        moved = False
        interrupted = False
        try:
            save('interrupting')
            if status.get('running'):
                interrupted = True
                runtime.stop(status)
            with runtime.exclusive():
                fixed._checked_install(home / 'bin', old_build)
                save('switching')
                os.replace(home / 'bin', directory / 'previous-bin')
                moved = True
                os.replace(candidate, home / 'bin')
                save('verifying')
            started = time.time()
            runtime.start()
            verified = runtime.verify(node_id, target_build, timeout, after=started)
            save('succeeded', running_build_id=target_build, registered=True,
                 running_pid=verified.get('pid'))
        except Exception as exc:
            save('restore_required', error=type(exc).__name__ + ': ' + str(exc))
            try:
                if moved:
                    current = runtime.status()
                    if current.get('running'):
                        _identity(current, node_id, target_build)
                        runtime.stop(current)
                    with runtime.exclusive():
                        if (home / 'bin').exists():
                            os.replace(home / 'bin', directory / 'failed-bin')
                        fixed._checked_install(directory / 'previous-bin', old_build)
                        os.replace(directory / 'previous-bin', home / 'bin')
                if interrupted or moved:
                    started = time.time()
                    runtime.start()
                    runtime.verify(node_id, old_build, timeout, after=data['created_at'])
                save('restored', running_build_id=old_build, registered=True)
            except Exception as restore:
                save('needs_operator', restore_error=type(restore).__name__ + ': ' + str(restore))
        return data


def command(argv):
    import argparse
    import tempfile
    from mino_scout.config import config_dir
    from mino_scout.tools.update.http_fetch import fetch_json, download_file
    from mino_scout.tools.update.self_update import pick_manifest_item
    parser = argparse.ArgumentParser(prog='mino-scout maintenance-replace')
    parser.add_argument('--maintenance-id', required=True)
    parser.add_argument('--original-operation-id', required=True)
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--expected-running-build', required=True)
    parser.add_argument('--build-id', required=True)
    parser.add_argument('--release-tag', required=True)
    parser.add_argument('--interrupt-service', action='store_true', required=True)
    args = parser.parse_args(argv)
    # The release origin is the configured official repository; never accept a download URL.
    manifest = fetch_json(fixed.fixed_url(args.release_tag))
    if manifest.get('build_id') != args.build_id:
        raise ValueError('release tag does not contain the requested fixed build')
    item = pick_manifest_item(manifest)
    layer = item['layers']['app']
    from urllib.parse import urlsplit
    origin = urlsplit(fixed.fixed_url(args.release_tag))
    url = urlsplit(layer['url'])
    if (url.scheme != 'https' or url.netloc != origin.netloc or url.query or url.fragment
            or not url.path.startswith(origin.path.rsplit('/', 1)[0] + '/')):
        raise ValueError('artifact URL is not in the fixed official release')
    with tempfile.TemporaryDirectory(prefix='scout-admin-artifact-') as directory:
        archive = Path(directory) / 'app.zip'
        download_file(layer['url'], archive)
        result = replace(config_dir(), maintenance_id=args.maintenance_id,
            original_operation_id=args.original_operation_id, node_id=args.node_id,
            old_build=args.expected_running_build, target_build=args.build_id,
            release_tag=args.release_tag, manifest=manifest, archive=archive,
            allow_interrupt=args.interrupt_service)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['state'] == 'succeeded' else 1
