#!/usr/bin/env python3
"""Real macOS LocalRuntime + temporary LaunchAgent; registration is a fixture sidecar, not Nexus."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
NODE = 'abcdef0123456789'


def worker(home):
    from mino_scout import service
    from mino_scout.config import config_dir
    assert config_dir().resolve() == home.resolve()
    with service.daemon_run_lock(stale_wait_sec=.5) as acquired:
        if not acquired:
            return
        service.write_pid()
        build = json.loads((home / 'bin/app/mino_scout/BUILD.json').read_text())
        registered = not ((home / 'fail-target').exists() and build['build_id'].startswith('0.1.196'))
        connection = {'connected': registered, 'registered': registered, 'state': 'registered' if registered else 'starting',
                      'last_registered_at': time.time() if registered else 0}
        while True:
            now = time.time()
            data = {'pid': os.getpid(), 'imported_version': build['build_id'].split('-')[0],
                    'process_build': build, 'updated_at': now,
                    'connection': {**connection, 'updated_at': now},
                    'runtime_identity': {'config_dir': str(home), 'executable': __import__('psutil').Process().exe()}}
            temp = home / 'sidecar.tmp'
            temp.write_text(json.dumps(data)); temp.replace(home / 'scout_runtime.json')
            time.sleep(.1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--worker-home', type=Path)
    ap.add_argument('--helper', type=Path)
    ap.add_argument('--manifest', type=Path)
    ap.add_argument('--archive', type=Path)
    args = ap.parse_args()
    if args.helper or os.environ.get('MINO_ADMIN_FIXTURE_FROZEN') == '1':
        sys.frozen = True
    if args.worker_home:
        worker(args.worker_home); return
    from check_admin_crash_recovery import prepare
    from check_admin_maintenance import OLD, NEW
    from mino_scout.tools.update import admin_maintenance as admin
    domain = f'gui/{os.getuid()}'
    for fail in (False, True):
        with tempfile.TemporaryDirectory(prefix='mino-isolated-launchagent-') as directory:
            home = Path(directory); prepare(home)
            (home / 'config.json').write_text(json.dumps({'scout_id': NODE, **({'nexus_url':'https://fixture.invalid'} if args.helper else {})}))
            label = 'com.mino.fixture.admin.' + uuid.uuid4().hex
            job = domain + '/' + label
            os.environ.update(MINO_SCOUT_HOME=str(home), MINO_SCOUT_DEV_HOME=str(home))
            script = home / 'bin/mino-scout'
            script.write_text('#!/bin/sh\nexec /bin/launchctl kickstart ' + job + '\n')
            script.chmod(0o755)
            plist = home / 'fixture.plist'
            plist.write_bytes(plistlib.dumps({'Label': label,
                'ProgramArguments': [sys.executable, str(Path(__file__).resolve()), '--worker-home', str(home)],
                'EnvironmentVariables': {'MINO_SCOUT_HOME': str(home), 'MINO_SCOUT_DEV_HOME': str(home), 'MINO_ADMIN_FIXTURE_FROZEN': '1' if args.helper else '0'},
                'RunAtLoad': True, 'KeepAlive': False,
                'StandardErrorPath': str(home / 'worker.err')}))
            subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(plist)], check=True)
            runtime = admin.LocalRuntime(home)
            try:
                deadline = time.time() + 15
                while time.time() < deadline:
                    status = runtime.status()
                    if status.get('running') and status.get('connection', {}).get('registered'):
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError((home / 'worker.err').read_text())
                # Real process guard: a forged generation must never signal the live LaunchAgent.
                captured = runtime.status()
                wrong = json.loads(json.dumps(captured)); wrong['process_identity']['created'] -= 1
                try:
                    runtime.stop(wrong)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('wrong generation was signaled')
                assert runtime.status()['process_identity'] == captured['process_identity']
                wrong_exe = json.loads(json.dumps(captured)); wrong_exe['process_identity']['exe'] = '/not/the/captured/executable'
                try:
                    runtime.stop(wrong_exe)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('wrong executable was signaled')
                assert runtime.status()['process_identity'] == captured['process_identity']
                # Replace a genuine LaunchAgent generation A with B before any maintenance.
                stale_start = {'after': captured['process_identity']['created'] - .01,
                    'previous_process': None, 'process_identity': captured['process_identity']}
                subprocess.run(['/bin/launchctl', 'kickstart', '-k', job], check=True, timeout=15)
                deadline = time.time() + 15
                while time.time() < deadline:
                    try:
                        replacement = runtime.status()
                        if (replacement.get('process_identity') != captured['process_identity']
                                and replacement.get('connection', {}).get('registered')):
                            break
                    except RuntimeError:
                        pass
                    time.sleep(.1)
                else:
                    raise AssertionError('temporary supervisor did not replace A')
                try:
                    runtime.verify(NODE, OLD, .2, start=stale_start)
                except RuntimeError as exc:
                    assert 'replaced' in str(exc)
                else:
                    raise AssertionError('real supervisor B accepted as A')
                assert runtime.status()['process_identity'] == replacement['process_identity']
                print('PASS: real LaunchAgent A->B replacement rejected; B remains running and unsignaled')
                if fail:
                    (home / 'fail-target').touch()
                if args.helper:
                    completed = subprocess.run([str(args.helper), 'maintenance-replace', '--home', str(home),
                        '--maintenance-id', 'actual-localruntime', '--original-operation-id', 'original-expired',
                        '--node-id', NODE, '--expected-running-build', OLD, '--build-id', NEW,
                        '--release-tag', 'v0.1.196', '--interrupt-service', '--verification-timeout', '3'],
                        capture_output=True, text=True, timeout=180)
                    if not completed.stdout.strip():
                        raise RuntimeError(completed.stderr)
                    result = json.loads(completed.stdout)
                else:
                    result = admin.replace(home, maintenance_id='actual-localruntime', original_operation_id='original-expired',
                        node_id=NODE, old_build=OLD, target_build=NEW, release_tag='v0.1.196',
                        manifest=json.loads(args.manifest.read_text()), archive=args.archive, allow_interrupt=True,
                        runtime=runtime, timeout=3)
                assert result['state'] == ('restored' if fail else 'succeeded'), result
                final = runtime.status()
                assert final['connection']['registered'] and final['connection']['connected']
                assert final['running_build']['build_id'] == (OLD if fail else NEW)
                assert result['verified_process'] == final['process_identity']
                print('PASS: real macOS LocalRuntime/temp LaunchAgent; failure=', fail, 'state=', result['state'],
                      'pid=', final['pid'], 'generation=', final['process_identity']['created'])
            finally:
                subprocess.run(['/bin/launchctl', 'bootout', job], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    main()
