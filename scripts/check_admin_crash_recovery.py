#!/usr/bin/env python3
"""SIGKILL helper at every bin/restore rename; recover explicitly in a fresh process."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_admin_maintenance import Runtime, OLD, NEW
from mino_scout.tools.update import admin_maintenance as admin


def prepare(home):
    (home / 'bin/app/mino_scout').mkdir(parents=True)
    (home / 'bin/app/mino_scout/BUILD.json').write_text(json.dumps({'build_id': OLD,
        'source_commit': '45a478742cd50599fa9948fc5a34d2026631af0e', 'dirty': False}))
    (home / 'bin/mino-scout').write_text('fixture executable marker')
    (home / 'bin/layers.txt').write_text('app 0.1.195\nruntime rt-74eb1c232e\nbrowser bw-a62118a0c0\n')
    (home / 'accounts').mkdir(); (home / 'updates').mkdir()
    (home / 'accounts/pending.json').write_text('{"sync_state":"pending","attempt":"original"}')
    (home / 'updates/original.json').write_text('{"state":"expired","history":"unchanged"}')
    (home / 'config.json').write_text('{"scout_id":"fixture-node"}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--manifest', required=True, type=Path)
    ap.add_argument('--archive', required=True, type=Path)
    ap.add_argument('--worker-home', type=Path)
    ap.add_argument('--phase')
    args = ap.parse_args()
    if args.worker_home:
        home = args.worker_home
        os.environ.update(MINO_SCOUT_HOME=str(home), MINO_SCOUT_DEV_HOME=str(home))
        runtime = Runtime(home, fail='failed_bin' in args.phase or 'restore_bin' in args.phase)
        def crash(phase):
            if phase == args.phase:
                os.kill(os.getpid(), signal.SIGKILL)
        admin.replace(home, maintenance_id='crash-maintenance', original_operation_id='original-expired',
            node_id='fixture-node', old_build=OLD, target_build=NEW, release_tag='v0.1.196',
            manifest=json.loads(args.manifest.read_text()), archive=args.archive, allow_interrupt=True,
            runtime=runtime, fault_hook=crash)
        raise AssertionError('fault hook not reached')
    for phase in [when + rename for rename in ('old_bin', 'candidate_bin', 'failed_bin', 'restore_bin')
                  for when in ('before_', 'after_')]:
        with tempfile.TemporaryDirectory(prefix='scout-killed-helper-') as directory:
            home = Path(directory); prepare(home)
            preserved = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                (home / 'accounts/pending.json', home / 'updates/original.json', home / 'config.json')}
            process = subprocess.run([sys.executable, __file__, '--manifest', str(args.manifest),
                '--archive', str(args.archive), '--worker-home', str(home), '--phase', phase])
            assert process.returncode == -signal.SIGKILL, phase
            runtime = Runtime.__new__(Runtime)
            runtime.home, runtime.fail, runtime.race, runtime.process, runtime.starts = home, False, False, None, 0
            try:
                with patch.dict(os.environ, {'MINO_SCOUT_HOME':str(home), 'MINO_SCOUT_DEV_HOME':str(home)}):
                    result = admin.recover(home, maintenance_id='crash-maintenance', runtime=runtime, original_operation_id='original-expired',
                        node_id='fixture-node', old_build=OLD, target_build=NEW, release_tag='v0.1.196', allow_interrupt=True)
                    assert result['state'] == 'restored', (phase, result)
                    assert runtime.loaded['build_id'] == OLD
                    starts = runtime.starts
                    assert admin.recover(home, maintenance_id='crash-maintenance', runtime=runtime, original_operation_id='original-expired',
                        node_id='fixture-node', old_build=OLD, target_build=NEW, release_tag='v0.1.196', allow_interrupt=True) == result
                    assert runtime.starts == starts
                assert all(hashlib.sha256(p.read_bytes()).hexdigest() == digest for p, digest in preserved.items())
                print('PASS: SIGKILL at', phase, '-> verified old tree/service restored; repeat recovery idempotent')
            finally:
                if runtime.process and runtime.process.poll() is None:
                    runtime.stop(runtime.status())
    with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
        home = Path(first); prepare(home)
        with patch.dict(os.environ, {'MINO_SCOUT_HOME':second, 'MINO_SCOUT_DEV_HOME':second}):
            try:
                admin.recover(home, maintenance_id='crash-maintenance', original_operation_id='original-expired',
                    node_id='fixture-node', old_build=OLD, target_build=NEW, release_tag='v0.1.196', allow_interrupt=True)
            except ValueError as exc:
                assert 'canonical home' in str(exc)
            else:
                raise AssertionError('mixed home roots were accepted')
    print('PASS: mismatched installation roots rejected before any process operation')


if __name__ == '__main__':
    main()
