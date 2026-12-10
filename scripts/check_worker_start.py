#!/usr/bin/env python3
"""Check the actual worker submit path; all records live in a disposable directory."""
import multiprocessing
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

def _fail_before_worker(*args):
    raise SystemExit(77)


def failure_receipt():
    import os
    import tempfile
    from dataclasses import asdict
    from types import SimpleNamespace
    from unittest.mock import patch
    from mino_scout.runtime.records import RecordStore
    from mino_scout.runtime.worker_probe import _wait
    from mino_scout.server_comm import script_records as records, protocol as P
    context = multiprocessing.get_context('spawn')
    def process(**kwargs):
        return context.Process(**{**kwargs, 'target': _fail_before_worker})
    replacement = SimpleNamespace(Event=context.Event, Pipe=context.Pipe, Process=process)
    with tempfile.TemporaryDirectory(prefix='worker-start-failure-') as tmp:
        root = Path(tmp) / 'source'; root.mkdir()
        platform = 'win' if os.name == 'nt' else 'mac'
        (root / 'config.yaml').write_text(f'apps:\n  fixture:\n    platform: {platform}\n')
        store = RecordStore(Path(tmp) / 'records')
        core = SimpleNamespace(node_id='fixture', binding_guard=SimpleNamespace(process_generation='fixture'))
        manager = records.ScriptRecords(core, store, 'fixture', 'fixture', origin='http://127.0.0.1:50101')
        payload = P.ScriptRun(run_id='failure', task_id='failure', session_id='failure', attempt_id='failure',
            case_id='fixture', sn='fixture', platform=platform, repo_url='', owner_user_id='fixture',
            execution_kind='debug', workspace=str(root))
        request = P.Execute(run_id='failure', step_idx=0, sn='fixture', capability_id='script.submit',
            platform=platform, params=asdict(payload), device_hint={'app_key': 'fixture'})
        try:
            with patch.object(records.multiprocessing, 'get_context', return_value=replacement):
                manager.submit(request)
            result = _wait(lambda: store.status('failure', 'failure'), lambda row: row['sealed'])
            assert result['reason_code'] == 'worker_start_failed', result
            assert result['execution_started'] == 'no' and result['failure_stage'] == 'admission', result
            assert result['resource_isolated'] is False and result['started_at'] is None, result
            assert 'exitcode=77' in result['summary'], result
            print('PASS: pre-execution worker exit reports startup failure, not unknown device write')
        finally:
            manager.close()


def _park_at_shutdown(root, payload, _req, pipe, stop, _connected, _changed, _interrupted,
                      launch, _origin, legacy_root=None, local_pipe=None, desktop_identity=None):
    from mino_scout.runtime.records import RecordStore
    assert launch.wait(5)
    store = RecordStore(Path(root), legacy_root=Path(legacy_root) if legacy_root is not None else None)
    task, attempt = payload["task_id"], payload["attempt_id"]
    assert store.start(task, attempt)
    assert stop.wait(10)
    assert store.status(task, attempt)["cancel_requested"]
    # Simulate the old worker's generic event reason after cooperative stop.
    pipe.send({"kind": "result", "outcome": {"status": "blocked", "reason_code": "script_timeout",
              "execution_started": "unknown", "resource_isolated": True}})
    pipe.close()
    for endpoint in local_pipe or ():
        endpoint.close()


def shutdown_receipt():
    import os
    import tempfile
    from dataclasses import asdict
    from unittest.mock import patch
    from mino_scout.core import ScoutCore
    from mino_scout.runtime.records import RecordStore
    from mino_scout.runtime.worker_probe import _wait
    from mino_scout.server_comm import script_records as records, protocol as P

    with tempfile.TemporaryDirectory(prefix='worker-close-receipt-') as tmp:
        root = Path(tmp) / 'source'
        root.mkdir()
        platform = 'win' if os.name == 'nt' else 'mac'
        (root / 'config.yaml').write_text('\n'.join(('apps:', '  fixture:', f'    platform: {platform}', '')))
        store = RecordStore(Path(tmp) / 'records')
        core = ScoutCore({}, node_id="fixture")
        with patch.object(records, "_worker", _park_at_shutdown):
            manager = records.ScriptRecords(core, store, 'fixture', 'fixture', origin='https://fixture.invalid')
            payload = P.ScriptRun(run_id='closing', task_id='closing', session_id='closing', attempt_id='closing',
                case_id='fixture', sn='fixture', platform=platform, repo_url='', owner_user_id='fixture',
                execution_kind='debug', workspace=str(root))
            request = P.Execute(run_id='closing', step_idx=0, sn='fixture', capability_id='script.submit',
                platform=platform, params=asdict(payload), device_hint={'app_key': 'fixture'})
            try:
                manager.submit(request)
                _wait(lambda: store.status('closing', 'closing'), lambda row: row['started_at'] is not None)
                manager.close()
                row = store.status('closing', 'closing')
                assert row["cancel_requested"] and row["sealed"] and row["reason_code"] == "cancelled", row
                assert row["execution_started"] == "unknown" and row["resource_isolated"] is True, row
            finally:
                manager.close()
    print('PASS: daemon shutdown durably requests cancellation before signalling worker, retaining unknown-write isolation')


if __name__ == '__main__':
    multiprocessing.freeze_support()
    from mino_scout.runtime.worker_probe import run
    result = run()
    failure_receipt()
    shutdown_receipt()
    raise SystemExit(result)
