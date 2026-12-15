#!/usr/bin/env python3
"""Exact start-token verification and recovery parameter mismatch with zero side effects."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_admin_maintenance import Runtime, OLD, NEW
from check_admin_crash_recovery import prepare
from mino_scout.tools.update import admin_maintenance as admin


def verify_probe():
    identity = {'pid': 100, 'created': 101, 'exe': '/fixture/scout'}
    status = {'running': True, 'scout_id': 'fixture-node', 'process_identity': identity,
              'connection': {'connected': True, 'registered': True, 'last_registered_at': 103}}
    runtime = admin.LocalRuntime(Path('/unused'))
    for build in (OLD, NEW):
        sample = {**status, 'running_build': {'build_id': build, 'dirty': False}}
        start = {'after': 100, 'previous_process': None, 'process_identity': identity}
        with patch.object(runtime, 'status', return_value=sample):
            assert runtime.verify('fixture-node', build, .1, start=start)['process_identity'] == identity
        for replacement in ({'pid': 101, 'created': 102, 'exe': '/fixture/scout'},
                            {'pid': 100, 'created': 102, 'exe': '/fixture/scout'},
                            {'pid': 100, 'created': 101, 'exe': '/fixture/other'}):
            with patch.object(runtime, 'status', return_value={**sample, 'process_identity': replacement}), \
                    patch.object(runtime, 'stop', side_effect=AssertionError('verify must not signal')):
                try:
                    runtime.verify('fixture-node', build, .1, start=start)
                except RuntimeError as exc:
                    assert 'replaced' in str(exc)
                else:
                    raise AssertionError('replacement process accepted as successful')
    print('PASS: exact A token required for target and old-build registration; B PID/birth/executable never accepted or signaled')


class ReplacingRuntime(Runtime):
    def __init__(self, home, replace_build):
        self.replace_build, self.injected, self.admin_stop_pids = replace_build, False, []
        super().__init__(home)

    def stop(self, expected):
        self.admin_stop_pids.append(expected['pid'])
        return super().stop(expected)

    def verify(self, node, build, timeout, *, start):
        if self.replace_build == OLD and build == NEW:
            raise RuntimeError('fixture target failed startup')
        if build == self.replace_build and not self.injected:
            self.injected = True
            # An independent supervisor replaces A with B; this is not an admin signal.
            Runtime.stop(self, self.status())
            Runtime.start(self)
            self.replacement_pid = self.process.pid
        return admin.LocalRuntime.verify(self, node, build, .1, start=start)


def tree(home):
    return {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in home.rglob('*') if p.is_file()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--manifest', type=Path, required=True)
    ap.add_argument('--archive', type=Path, required=True)
    args = ap.parse_args()
    verify_probe()
    for replacement_build in (NEW, OLD):
        with tempfile.TemporaryDirectory(prefix='admin-start-token-') as directory:
            home = Path(directory); prepare(home)
            runtime = ReplacingRuntime(home, replacement_build)
            expected = dict(original_operation_id='original-expired', node_id='fixture-node', old_build=OLD,
                            target_build=NEW, release_tag='v0.1.196', allow_interrupt=True)
            try:
                with patch.dict(os.environ, {'MINO_SCOUT_HOME':str(home), 'MINO_SCOUT_DEV_HOME':str(home)}):
                    result = admin.replace(home, maintenance_id='identity-maintenance', runtime=runtime,
                        manifest=json.loads(args.manifest.read_text()), archive=args.archive, **expected)
                    assert result['state'] == 'needs_operator' and result['registered'] is None, result
                    assert runtime.replacement_pid not in runtime.admin_stop_pids
                    assert runtime.process.poll() is None
                    before = tree(home)
                    for key, bad in (('original_operation_id', 'other-original'), ('node_id', 'other-node'),
                                     ('old_build', 'different-old'), ('target_build', 'different-target'),
                                     ('release_tag', 'other-release'), ('allow_interrupt', False)):
                        with patch.object(runtime, 'status', side_effect=AssertionError('no process observation')), \
                                patch.object(runtime, 'stop', side_effect=AssertionError('no signal')):
                            try:
                                admin.recover(home, maintenance_id='identity-maintenance', runtime=runtime,
                                              **{**expected, key: bad})
                            except ValueError:
                                pass
                            else:
                                raise AssertionError('recovery parameter mismatch accepted: ' + key)
                        assert tree(home) == before
                    print('PASS: supervisor replaces start A with B for', replacement_build,
                          '-> needs_operator; B alive and not signaled; all recovery parameter mismatches leave tree/receipt unchanged')
            finally:
                if runtime.process.poll() is None:
                    Runtime.stop(runtime, runtime.status())


if __name__ == '__main__':
    main()
