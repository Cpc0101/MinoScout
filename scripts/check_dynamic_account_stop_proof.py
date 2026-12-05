#!/usr/bin/env python3
"""Sealed local receipts distinguish read-only misses from possible writes."""
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.dynamic_account_proof import audited_source
from mino_scout.runtime.script_exec import ScriptAbort, _failure
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.nexus_link import call


def main():
    with tempfile.TemporaryDirectory(prefix="scout-safe-requeue-") as root:
        store = RecordStore(Path(root))
        store_id = store.admission_store_id("task")
        denial = P.Result(run_id="task", step_idx=-1, status=P.EventStatus.FAIL,
            error="resource_account_missing", data={"reason_code": "resource_account_missing",
                "reason_detail": {"dynamic_account_retry_candidate": True}})
        for aid, writing, stopped, browser_closed, expected in (
                ("safe", False, True, True, "none"), ("write", True, True, True, "unconfirmed"),
                ("running", False, False, True, "unconfirmed"), ("browser", False, True, False, "unconfirmed"),
                ("unaudited", False, True, True, "unconfirmed")):
            store.create("task", aid, {"task_id": "task", "run_id": "task", "session_id": aid, "owner_user_id": "owner",
                "execution_kind": "case", "record_store_id": store_id, "platform": "web"}, aid, expected_store_id=store_id)
            assert store.start("task", aid)
            source = b"import socket" if aid == "unaudited" else b"import re"
            store.append("task", aid, "run/admission", {"passed": True, "requeue_audited_source": audited_source({"case.py": source})})
            store.append("task", aid, "tool/result", {"capability_id": "checkout", "executor_used": "scout"})
            call_data = {"capability_id": "tap" if writing else "hierarchy", "effect_class": "write" if writing else "read"}
            store.append("task", aid, "tool/call", call_data)
            if not writing:
                store.append("task", aid, "tool/result", call_data)
            recorder = SimpleNamespace(task_id="task", attempt_id=aid, append=lambda event, data: store.append("task", aid, event, data))
            case = SimpleNamespace(core=SimpleNamespace(nexus_call=Mock(return_value=denial)), run_id="task",
                                   session_id=aid, _recorder=recorder, _sn="webdemo", _platform="web")
            try:
                call(case, "script.callback", {"op": "account", "slot": "seller"}, 5)
            except ScriptAbort as exc:
                outcome = _failure(exc, None)
                assert outcome["nexus_error"]["account_blocker"]["dynamic_account_retry_candidate"] is True
            else:
                raise AssertionError("account denial was accepted")
            summary = store._finish("task", aid, {**outcome, "execution_stopped": stopped,
                                                  "browser_closed": browser_closed})
            assert summary["sealed"] and summary["record_store_id"] == store_id
            assert summary["dynamic_account_proof"]["external_write"] == expected, summary
            assert summary["resource_isolated"] is (expected != "none")
        print("PASS: real Scout seals no-write account denial; unfinished writes, untracked code, live worker and open browser are not certified")


if __name__ == "__main__":
    main()
