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
        import psutil
        status = collect_status()
        if status.get('running'):
            proc = psutil.Process(status['pid'])
            status['process_identity'] = {'pid': proc.pid, 'created': proc.create_time(),
                                          'exe': str(Path(proc.exe()).resolve())}
            identity = status.get('running_identity') or {}
            if (Path(identity.get('config_dir', '/missing')).resolve() != self.home.resolve()
                    or str(Path(identity.get('executable', '/missing')).resolve()) != status['process_identity']['exe']
                    or (status.get('connection') or {}).get('updated_at', 0) < status['process_identity']['created']):
                raise RuntimeError('runtime sidecar is not bound to this process executable/generation/home')
        return status

    def stop(self, expected):
        import psutil
        identity = expected.get('process_identity')
        if not identity or self.status().get('process_identity') != identity:
            raise RuntimeError('process generation/executable changed before interruption')
        process = psutil.Process(identity['pid'])
        def same():
            return (process.create_time() == identity['created']
                    and str(Path(process.exe()).resolve()) == identity['exe'])
        if not same():
            raise RuntimeError('process identity no longer matches captured generation')
        process.terminate()
        try:
            process.wait(timeout=15)
        except psutil.TimeoutExpired:
            if not same():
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
        self._before_start = self.status().get('process_identity')
        if self._before_start is not None:
            raise RuntimeError('a replacement process exists before this start; no signal sent')
        started = time.time()
        subprocess.run([str(exe), 'start'], env={**os.environ, 'MINO_SCOUT_HOME': str(self.home)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30, check=True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                identity = self.status().get('process_identity')
            except RuntimeError:
                identity = None
            if identity and identity['created'] >= started:
                return {'after': started, 'previous_process': None, 'process_identity': identity}
            time.sleep(.1)
        raise RuntimeError('newly started process identity not confirmed')

    def verify(self, node, build, timeout, *, start):
        if not start.get('process_identity'):
            raise RuntimeError('start process identity is missing')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                status = self.status()
            except RuntimeError:
                time.sleep(.1)
                continue
            if status.get('process_identity') and status['process_identity'] != start['process_identity']:
                raise RuntimeError('started process was replaced; no success or signal for replacement')
            connection = status.get('connection') or {}
            if (status.get('running') is True and status.get('scout_id') == node
                    and (status.get('running_build') or {}).get('build_id') == build
                    and (status.get('running_build') or {}).get('dirty') is False
                    and connection.get('connected') is True and connection.get('registered') is True
                    and connection.get('last_registered_at', 0) >= start['after']
                    and status.get('process_identity') == start['process_identity']
                    and status.get('process_identity') != start.get('previous_process')
                    and (status.get('process_identity') or {}).get('created', 0) >= start['after']):
                return status
            time.sleep(.2)
        raise RuntimeError('loaded build and registered connection not verified')


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root)
        if '__pycache__' in rel.parts or path.suffix == '.pyc':
            continue
        digest.update(str(rel).encode() + b'\0')
        if path.is_symlink():
            digest.update(b'link:' + os.readlink(path).encode())
        elif path.is_file():
            digest.update(bytes.fromhex(_digest(path)))
    return digest.hexdigest()


def _verified_tree(path, build, commit, expected):
    result = fixed._checked_install(path, build, commit)
    if _tree_digest(path) != expected:
        raise RuntimeError('installation tree differs from the verified staged identity')
    return result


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
    size, digest = archive.stat().st_size, _digest(archive)
    combined = size == item['bytes'] and digest == item['sha256']
    if not combined and (size != app['bytes'] or digest != app['sha256']):
        raise ValueError('fixed complete/app artifact size or digest mismatch')
    current = home / 'bin'
    previous = fixed._checked_install(current, old_build)
    installed = parse_layers_txt((current / 'layers.txt').read_text()) or {}
    if installed.get('browser') != app.get('requires_browser'):
        raise ValueError('administrator replacement requires matching preserved browser')
    if not combined and installed.get('runtime') != app['requires_runtime']:
        raise ValueError('app-only administrator replacement requires matching runtime')
    payload = fixed.unpack(archive, directory / 'payload')
    incoming = parse_layers_txt((payload / 'layers.txt').read_text()) or {}
    if incoming.get('app') != app['key']:
        raise ValueError('artifact app layer differs from fixed manifest')
    candidate = directory / 'candidate-bin'
    shutil.copytree(current, candidate, symlinks=True)
    if combined:
        runtime_key = item['layers']['runtime']['key']
        if incoming.get('runtime') != runtime_key or runtime_key != app['requires_runtime']:
            raise ValueError('complete artifact runtime/app contract mismatch')
        if not (payload / 'runtime').is_dir():
            raise ValueError('complete artifact has no runtime payload')
        for child in list(candidate.iterdir()):
            if child.name not in {'app', 'ms-playwright', 'layers.txt'}:
                fixed.remove_staged(child)
        for child in (payload / 'runtime').iterdir():
            if child.name in {'app', 'ms-playwright', 'layers.txt'}:
                raise ValueError('runtime payload crosses layer boundary')
            fixed.copy_path(child, candidate / child.name)
        installed['runtime'] = runtime_key
    shutil.rmtree(candidate / 'app')
    shutil.copytree(payload / 'app', candidate / 'app', symlinks=False)
    (candidate / 'layers.txt').write_text(''.join(f'{k} {v}\n' for k, v in {**installed, 'app': app['key']}.items()))
    fixed._checked_install(candidate, target, manifest['source_commit'])
    # Manual no-migration restore of this exact backup is separate from manifest automatic_rollback.
    shutil.copytree(current, directory / 'verified-backup-bin', symlinks=True)
    fixed._checked_install(directory / 'verified-backup-bin', old_build, previous['source_commit'])
    return candidate


def _bound_home(home):
    from mino_scout.config import config_dir
    from mino_scout import service
    home = Path(home)
    if (home.is_symlink() or not home.is_dir()
            or any(Path(root()).resolve() != home.resolve()
                   for root in (config_dir, fixed.config_dir, service.config_dir))):
        raise ValueError('all status, installation and run locks must bind one canonical home')
    if Path(__file__).resolve().is_relative_to((home / 'bin').resolve()):
        raise ValueError('external stable helper required')
    return home.resolve()


def _save(receipt, data, state, **fields):
    data.update(state=state, **fields)
    fixed.save(receipt, data)


def _move(source, target, hook, phase):
    hook('before_' + phase)
    os.replace(source, target)
    for parent in {source.parent, target.parent}:
        fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    hook('after_' + phase)


def _restore(home, directory, data, runtime, timeout, hook):
    receipt = directory / 'receipt.json'
    params = data['params']
    old, target, node = params['old_build'], params['target_build'], params['node_id']
    current = runtime.status()
    current_path = home / 'bin'
    # A competing old process with an intact old tree is unchanged, not a fresh restore ACK.
    if current.get('running') and (current.get('running_build') or {}).get('build_id') == old and current_path.exists():
        _identity(current, node, old)
        _verified_tree(current_path, old, data['old_source_commit'], data['old_tree_sha256'])
        _save(receipt, data, 'unchanged', observed_registered=(current.get('connection') or {}).get('registered'),
              observed_process=current.get('process_identity'), registered=None)
        return data
    if current.get('running'):
        _identity(current, node, target)
        if not data.get('started_process') or current.get('process_identity') != data['started_process']:
            raise RuntimeError('current target process was not bound to this maintenance start; no signal sent')
        runtime.stop(current)
    with runtime.exclusive():
        if current_path.exists():
            build = fixed._checked_install(current_path, target if (directory / 'previous-bin').exists() else old)
            if build['build_id'] == target:
                _verified_tree(current_path, target, data['target_source_commit'], data['target_tree_sha256'])
                failed = directory / 'failed-bin'
                if failed.exists():
                    raise RuntimeError('failed-bin already exists; preserve both trees for review')
                _move(current_path, failed, hook, 'failed_bin')
        if not current_path.exists():
            previous = directory / 'previous-bin'
            if not previous.exists():
                previous = directory / 'restore-bin'
                if not previous.exists():
                    backup = directory / 'verified-backup-bin'
                    _verified_tree(backup, old, data['old_source_commit'], data['old_tree_sha256'])
                    shutil.copytree(backup, previous, symlinks=True)
            _verified_tree(previous, old, data['old_source_commit'], data['old_tree_sha256'])
            _move(previous, current_path, hook, 'restore_bin')
        _verified_tree(current_path, old, data['old_source_commit'], data['old_tree_sha256'])
        _save(receipt, data, 'restore_starting', registered=None)
    start = runtime.start()
    verified = runtime.verify(node, old, timeout, start=start)
    _save(receipt, data, 'restored', running_build_id=old, registered=True,
          verified_process=verified.get('process_identity'))
    return data


def recover(home, *, maintenance_id, original_operation_id, node_id, old_build, target_build,
            release_tag, allow_interrupt, runtime=None, timeout=90, fault_hook=None):
    home = _bound_home(home)
    if not fixed.ID.fullmatch(maintenance_id):
        raise ValueError('invalid maintenance identity')
    expected = dict(original_operation_id=original_operation_id, node_id=node_id, old_build=old_build,
                    target_build=target_build, release_tag=release_tag, allow_interrupt=allow_interrupt)
    if allow_interrupt is not True:
        raise ValueError('administrator interruption authorization required')
    directory = home / 'admin-maintenance' / maintenance_id
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError('maintenance directories cannot be symlinks')
    receipt = directory / 'receipt.json'
    if json.loads(receipt.read_text()).get('params') != expected:
        raise ValueError('recovery parameters do not match the immutable maintenance receipt')
    runtime = runtime or LocalRuntime(home)
    with fixed.lock():
        data = json.loads(receipt.read_text())
        if data.get('params') != expected:
            raise ValueError('recovery parameters changed before lock acquisition')
        if data['state'] in {'succeeded', 'restored', 'unchanged', 'preparation_failed'}:
            return data
        try:
            return _restore(home, directory, data, runtime, timeout, fault_hook or (lambda _: None))
        except Exception as exc:
            _save(receipt, data, 'needs_operator', registered=None,
                  restore_error=type(exc).__name__ + ': ' + str(exc))
            return data


def replace(home, *, maintenance_id, original_operation_id, node_id, old_build, target_build,
            release_tag, manifest, archive, allow_interrupt, runtime=None, timeout=90, fault_hook=None):
    if allow_interrupt is not True:
        raise ValueError('administrator interruption authorization required')
    if not fixed.ID.fullmatch(maintenance_id) or not fixed.ID.fullmatch(original_operation_id):
        raise ValueError('maintenance and original operation identities required')
    home = _bound_home(home)
    runtime = runtime or LocalRuntime(home)
    hook = fault_hook or (lambda _: None)
    params = dict(original_operation_id=original_operation_id, node_id=node_id, old_build=old_build,
                  target_build=target_build, release_tag=release_tag, allow_interrupt=True)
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
            return data
        if fixed.active():
            raise RuntimeError('existing installation helper must be reconciled, not replaced')
        status = runtime.status()
        _identity(status, node_id, old_build)
        if not status.get('process_identity'):
            raise RuntimeError('captured process creation time and executable required')
        directory.mkdir(mode=0o700)
        data = {'params': params, 'state': 'preparing', 'created_at': time.time(),
                'interrupted_outcomes_remain_unknown': True, 'original_history_modified': False,
                'registered': None, 'captured_process': status['process_identity'],
                'automatic_rollback_declared': manifest.get('compatibility', {}).get('automatic_rollback') is True}
        _save(receipt, data, 'preparing')
        try:
            candidate = stage(home, directory, manifest, Path(archive), old_build, target_build)
            data['old_source_commit'] = fixed._checked_install(home / 'bin', old_build)['source_commit']
            data['target_source_commit'] = manifest['source_commit']
            data['old_tree_sha256'] = _tree_digest(home / 'bin')
            if _tree_digest(directory / 'verified-backup-bin') != data['old_tree_sha256']:
                raise RuntimeError('old bin changed while its backup was being prepared')
            data['target_tree_sha256'] = _tree_digest(candidate)
        except Exception as exc:
            _save(receipt, data, 'preparation_failed', error=type(exc).__name__ + ': ' + str(exc))
            return data
        _save(receipt, data, 'prepared')
        fresh = runtime.status()
        _identity(fresh, node_id, old_build)
        if fresh.get('process_identity') != status['process_identity']:
            _save(receipt, data, 'unchanged', registered=None, error='process generation changed before interruption')
            return data
        try:
            _save(receipt, data, 'interrupting')
            runtime.stop(fresh)
            with runtime.exclusive():
                _verified_tree(home / 'bin', old_build, data['old_source_commit'], data['old_tree_sha256'])
                _save(receipt, data, 'switching')
                _move(home / 'bin', directory / 'previous-bin', hook, 'old_bin')
                _move(candidate, home / 'bin', hook, 'candidate_bin')
                _save(receipt, data, 'verifying')
            _save(receipt, data, 'starting_target', registered=None)
            start = runtime.start()
            _save(receipt, data, 'verifying_target', started_process=start.get('process_identity'), registered=None)
            verified = runtime.verify(node_id, target_build, timeout, start=start)
            _save(receipt, data, 'succeeded', running_build_id=target_build, registered=True,
                  verified_process=verified.get('process_identity'))
        except Exception as exc:
            _save(receipt, data, 'restore_required', registered=None, error=type(exc).__name__ + ': ' + str(exc))
            try:
                _restore(home, directory, data, runtime, timeout, hook)
            except Exception as restore:
                _save(receipt, data, 'needs_operator', registered=None,
                      restore_error=type(restore).__name__ + ': ' + str(restore))
        return data


def command(argv):
    import argparse
    import tempfile
    from mino_scout.config import config_dir
    from mino_scout.tools.update.http_fetch import fetch_json, download_file
    from mino_scout.tools.update.self_update import pick_manifest_item
    parser = argparse.ArgumentParser(prog='mino-scout maintenance-replace')
    parser.add_argument('--home', required=True)
    parser.add_argument('--archive', type=Path, help='Pre-staged official complete archive; manifest digest is mandatory')
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--verification-timeout', type=int, choices=range(1,301), default=90)
    parser.add_argument('--maintenance-id', required=True)
    parser.add_argument('--original-operation-id', required=True)
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--expected-running-build', required=True)
    parser.add_argument('--build-id', required=True)
    parser.add_argument('--release-tag', required=True)
    parser.add_argument('--interrupt-service', action='store_true', required=True)
    args = parser.parse_args(argv)
    os.environ['MINO_SCOUT_HOME'] = args.home
    os.environ['MINO_SCOUT_DEV_HOME'] = args.home
    _bound_home(args.home)
    if args.recover:
        result = recover(args.home, maintenance_id=args.maintenance_id, original_operation_id=args.original_operation_id,
            node_id=args.node_id, old_build=args.expected_running_build, target_build=args.build_id,
            release_tag=args.release_tag, allow_interrupt=args.interrupt_service, timeout=args.verification_timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['state'] in {'restored', 'unchanged', 'succeeded'} else 1
    # The release origin is the configured official repository; never accept a download URL.
    manifest = fetch_json(fixed.fixed_url(args.release_tag))
    if manifest.get('build_id') != args.build_id:
        raise ValueError('release tag does not contain the requested fixed build')
    item = pick_manifest_item(manifest)
    layer = item  # Administrator replacement stages the full fixed runtime/app package.
    from urllib.parse import urlsplit
    origin = urlsplit(fixed.fixed_url(args.release_tag))
    url = urlsplit(layer['url'])
    if (url.scheme != 'https' or url.netloc != origin.netloc or url.query or url.fragment
            or not url.path.startswith(origin.path.rsplit('/', 1)[0] + '/')):
        raise ValueError('artifact URL is not in the fixed official release')
    with tempfile.TemporaryDirectory(prefix='scout-admin-artifact-') as directory:
        archive = args.archive or (Path(directory) / 'complete.zip')
        if args.archive is None:
            download_file(layer['url'], archive)
        result = replace(config_dir(), maintenance_id=args.maintenance_id,
            original_operation_id=args.original_operation_id, node_id=args.node_id,
            old_build=args.expected_running_build, target_build=args.build_id,
            release_tag=args.release_tag, manifest=manifest, archive=archive,
            allow_interrupt=args.interrupt_service, timeout=args.verification_timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['state'] == 'succeeded' else 1
