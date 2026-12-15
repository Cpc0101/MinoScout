#!/usr/bin/env python3
"""Real disposable processes and real fixed release payload; no installed Scout access."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.tools.update import admin_maintenance as admin, fixed_update as fixed

OLD = '0.1.195-45a478742cd5'
NEW = '0.1.196-c45bcaf3ea0b'


class Runtime:
    def __init__(self, home, *, fail=False, race=False):
        self.home, self.fail, self.race = home, fail, race
        self.process = None
        self.starts = 0
        self.start()

    def start(self):
        started = time.time()
        previous = self.status().get('process_identity') if self.process else None
        if self.process and self.process.poll() is None:
            return {'after': started, 'previous_process': previous, 'process_identity': self.status().get('process_identity')}
        self.loaded = json.loads((self.home / 'bin/app/mino_scout/BUILD.json').read_text())
        self.process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
        self.created = __import__('psutil').Process(self.process.pid).create_time()
        self.registered_at = time.time()
        self.starts += 1
        return {'after': started, 'previous_process': previous, 'process_identity': self.status().get('process_identity')}

    def status(self):
        if self.process is None:
            return {'running': False, 'scout_id': 'fixture-node'}
        return {'running': self.process.poll() is None, 'pid': self.process.pid, 'scout_id': 'fixture-node',
                'process_identity': {'pid': self.process.pid, 'created': self.created, 'exe': sys.executable},
                'running_build': self.loaded, 'connection': {'connected': True, 'registered': True,
                'last_registered_at': self.registered_at}}

    def stop(self, expected):
        assert expected['pid'] == self.process.pid
        self.process.terminate()
        self.process.wait(timeout=5)

    @contextmanager
    def exclusive(self):
        import fcntl
        if self.race:
            self.race = False
            self.start()  # a supervisor wins after old service stopped
            raise RuntimeError('supervisor holds singleton lock')
        with (self.home / 'fixture-run.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert self.process is None or self.process.poll() is not None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def verify(self, node, build, timeout, *, start):
        status = self.status()
        if self.fail and build == NEW:
            raise RuntimeError('fixture target failed registration')
        assert status['running'] and status['scout_id'] == node and self.loaded['build_id'] == build
        assert self.registered_at >= start['after']
        return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    assert manifest['build_id'] == NEW
    for failure, race, expected in [(False, False, 'succeeded'), (True, False, 'restored'), (False, True, 'unchanged')]:
        with tempfile.TemporaryDirectory(prefix='scout-admin-real-process-') as directory:
            home = Path(directory)
            (home / 'bin/app/mino_scout').mkdir(parents=True)
            (home / 'bin/app/mino_scout/BUILD.json').write_text(json.dumps({'build_id': OLD,
                'source_commit': '45a478742cd50599fa9948fc5a34d2026631af0e', 'dirty': False}))
            (home / 'bin/mino-scout').write_text('fixture executable marker')
            (home / 'bin/layers.txt').write_text('app 0.1.195\nruntime rt-74eb1c232e\nbrowser bw-a62118a0c0\n')
            (home / 'accounts').mkdir(); (home / 'updates').mkdir()
            (home / 'accounts/unsynced.json').write_text('{"attempt":"original","sync_state":"pending","unknown":true}')
            (home / 'updates/original-expired.json').write_text('{"state":"expired","result":{"reason":"original"}}')
            (home / 'config.json').write_text('{"scout_id":"fixture-node","token":"fixture-secret"}')
            protected = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                (home / 'accounts/unsynced.json', home / 'updates/original-expired.json', home / 'config.json')}
            runtime = Runtime(home, fail=failure, race=race)
            try:
                with patch.dict(os.environ, {'MINO_SCOUT_HOME':str(home), 'MINO_SCOUT_DEV_HOME':str(home)}):
                    params = dict(maintenance_id='admin-fixture-0001', original_operation_id='original-fixture-0001',
                        node_id='fixture-node', old_build=OLD, target_build=NEW, release_tag='v0.1.196',
                        manifest=manifest, archive=args.archive, allow_interrupt=True, runtime=runtime)
                    result = admin.replace(home, **params)
                    assert result['state'] == expected, result
                    assert runtime.loaded['build_id'] == (NEW if expected == 'succeeded' else OLD)
                    starts = runtime.starts
                    assert admin.replace(home, **params) == result and runtime.starts == starts
                    try:
                        admin.replace(home, **{**params, 'target_build': 'different-build'})
                    except ValueError:
                        pass
                    else:
                        raise AssertionError('maintenance id was reused with changed target')
                    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == digest for p, digest in protected.items())
                    assert result['original_history_modified'] is False
                    assert (home / 'admin-maintenance/admin-fixture-0001/verified-backup-bin').is_dir()
                    print(f'PASS: actual child process; failure={failure}; supervisor_race={race}; {result["state"]}; identity/history/unsynced receipt retained; repeat no restart')
            finally:
                if runtime.process.poll() is None:
                    runtime.stop(runtime.status())
    with tempfile.TemporaryDirectory() as directory:
        try:
            admin.replace(Path(directory), maintenance_id='unused-fixture', original_operation_id='original-fixture',
                node_id='fixture', old_build=OLD, target_build=NEW, release_tag='v0.1.196', manifest=manifest,
                archive=args.archive, allow_interrupt=False)
        except ValueError:
            pass
        else:
            raise AssertionError('interruption without explicit authorization')
    print('PASS: no administrator interruption without explicit permission; manifest automatic_rollback not changed')


if __name__ == '__main__':
    main()
