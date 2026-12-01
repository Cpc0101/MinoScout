#!/usr/bin/env python3
"""Check debug lifecycle contracts in disposable workers, with no target actions."""
import multiprocessing
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime import debug_commands
from mino_scout.runtime.debug_probe import run
from mino_scout.runtime.records import RecordStore


def check_terminal_wait(tmp_path):
    store = RecordStore(tmp_path)
    task, attempt, request = "task", "attempt", "request"
    store.create(task, attempt, {"execution_kind": "debug"}, "payload")
    store.start(task, attempt)
    debug_commands.submit(store, task, attempt, {"client_request_id": request, "code": "pass"})
    debug_commands.take(store, task, attempt)
    before = store.status(task, attempt)["summary_version"]
    for i in range(100):
        store.append(task, attempt, "network/request", {"request_id": str(i)})
    old = store.wait(task, attempt, after_version=before, timeout_sec=0, request_id=request)
    assert old["changed"] and not old["wait_timed_out"] and old["command"]["state"] == "running"
    limited = store.wait(task, attempt, after_version=before, timeout_sec=0, request_id=request, terminal_only=True)
    assert limited["changed"] and limited["wait_timed_out"] and limited["terminal_only"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(store.wait, task, attempt, after_version=before, timeout_sec=3,
                              request_id=request, terminal_only=True)
        for i in range(100, 120):
            store.append(task, attempt, "network/request", {"request_id": str(i)})
        assert not waiting.done()
        debug_commands.finish(store, task, attempt, request, {"status": "pass"})
        result = waiting.result(timeout=4)
    assert result["command"]["state"] == "completed" and not result["wait_timed_out"]
    try:
        store.wait(task, attempt, timeout_sec=0, terminal_only=True)
    except ValueError as exc:
        assert str(exc) == "debug_terminal_wait_requires_request"
    else:
        raise AssertionError("terminal-only wait without a request was not rejected")
    print("PASS: original command terminal wait ignores 120 ordinary events; legacy cursor wait still wakes")

if __name__ == '__main__':
    multiprocessing.freeze_support()
    with tempfile.TemporaryDirectory(prefix="mino-terminal-wait-") as folder:
        check_terminal_wait(Path(folder))
    run()
