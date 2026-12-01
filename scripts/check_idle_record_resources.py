"""Check idle record polling in disposable databases, including concurrent claiming."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime import debug_commands
from mino_scout.runtime.records import RecordStore, Recorder

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def measure(fn, count=200):
    start_cpu, start_wall = time.process_time(), time.perf_counter()
    for _ in range(count):
        fn()
    return {"calls": count, "cpu_ms": (time.process_time() - start_cpu) * 1000,
            "wall_ms": (time.perf_counter() - start_wall) * 1000}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline_directory', type=Path)
    args = parser.parse_args()
    old_records = load(args.baseline_directory / 'records.before.py', 'before_records')
    old_commands = load(args.baseline_directory / 'debug_commands.before.py', 'before_debug_commands')
    with tempfile.TemporaryDirectory(prefix='mino-idle-resources-') as folder:
        store = RecordStore(Path(folder))
        store.create('task', 'attempt', {'execution_kind': 'debug'}, 'payload')
        store.start('task', 'attempt')
        debug_commands.submit(store, 'task', 'attempt', {'client_request_id': 'seed', 'code': 'pass\n# ' + 'x'*4096})
        debug_commands.take(store, 'task', 'attempt')
        debug_commands.finish(store, 'task', 'attempt', 'seed', {'status': 'pass'})
        with store._db('task') as db:
            body = db.execute('SELECT body FROM debug_commands LIMIT 1').fetchone()[0]
            db.executemany("INSERT INTO debug_commands(attempt_id,request_id,fingerprint,body,state,created_at,result) VALUES('attempt',?,'fixture',?,'completed',?,'{}')",
                           [(f'completed-{i}', body, float(i)) for i in range(1000)])
        sql = []
        original_db = store._db
        def traced(*args, **kwargs):
            db = original_db(*args, **kwargs)
            db.set_trace_callback(sql.append)
            return db
        store._db = traced
        metrics = {'completed_commands': 1001}
        for label, take in [('before', old_commands.take), ('after', debug_commands.take)]:
            sql.clear()
            metrics[f'idle_take_{label}'] = measure(lambda: take(store, 'task', 'attempt'))
            metrics[f'idle_take_{label}']['writer_transactions'] = sum(query == 'BEGIN IMMEDIATE' for query in sql)
        assert metrics['idle_take_before']['writer_transactions'] == 200
        assert metrics['idle_take_after']['writer_transactions'] == 0
        for label, cls in [('before', old_records.Recorder), ('after', Recorder)]:
            recorder = cls(store, 'task', 'attempt')
            sql.clear()
            metrics[f'cancel_poll_{label}'] = measure(lambda: recorder.cancelled())
            metrics[f'cancel_poll_{label}']['selects'] = sum(query.startswith('SELECT') for query in sql)
            assert recorder.cancelled() is False
        recorder = Recorder(store, 'task', 'attempt')
        assert not recorder.cancelled()
        store.cancel('task', 'attempt')
        assert recorder.cancelled() and store.status('task', 'attempt')['cancel_requested']
        for cls in [old_records.Recorder, Recorder]:
            try:
                cls(store, 'task', 'missing').cancelled()
            except FileNotFoundError as error:
                assert str(error) == 'record_missing'
            else:
                raise AssertionError('missing record accepted')
        store._db = original_db
        store.create('race', 'attempt', {'execution_kind': 'debug'}, 'payload')
        store.start('race', 'attempt')
        debug_commands.submit(store, 'race', 'attempt', {'client_request_id': 'claim', 'code': 'pass'})
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: debug_commands.take(store, 'race', 'attempt'), range(8)))
        assert sum(result is not None for result in results) == 1
        with store._db('race') as db:
            assert db.execute("SELECT COUNT(*) FROM events WHERE type='debug/taken'").fetchone()[0] == 1
        debug_commands.finish(store, 'race', 'attempt', 'claim', {'status': 'pass'})
        debug_commands.submit(store, 'race', 'attempt', {'client_request_id': 'cancelled', 'code': 'pass'})
        debug_commands.cancel(store, 'race', 'attempt', 'cancelled')
        assert debug_commands.take(store, 'race', 'attempt') is None
        metrics['atomic_claim_and_cancellation_checks'] = 'passed'
        print(json.dumps(metrics, indent=2))

if __name__ == '__main__':
    main()
