#!/usr/bin/env python3
"""Verify account-denial projection omits credentials and never authorizes replay."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime.script_exec import ScriptAbort, _failure
from mino_scout.server_comm import protocol as P
from mino_scout.server_comm.nexus_link import call


def main():
    denial = P.Result(run_id="mine", step_idx=-1, status=P.EventStatus.FAIL,
        summary="private@example.invalid:secret-value", error="resource_account_lease_held",
        data={"reason_code": "resource_account_lease_held", "reason_detail": {
            "holder_run_id": "other-user-run", "holder_isolated": True, "holder_slot": "secret-slot",
            "retryable": True, "holder_account_id": "private@example.invalid",
            "password": "secret-value", "automatic_replay_allowed": True,
        }})
    ask = Mock(return_value=denial)
    case = SimpleNamespace(core=SimpleNamespace(nexus_call=ask), run_id="mine", session_id="session",
                           _recorder=None, _sn="device", _platform="web")
    try:
        call(case, "case.account", {"slot": "script-slot"}, 5)
    except ScriptAbort as exc:
        assert exc.status == "blocked" and exc.reason_code == "nexus_rejected"
        outcome = _failure(exc, None)
        assert outcome["nexus_error"]["account_blocker"] == {
            "category": "account_occupied", "holder_scope": "other_run", "holder_isolated": True,
            "resource_retryable": True, "automatic_replay_allowed": False,
        }
        encoded = json.dumps(outcome, ensure_ascii=False)
        assert all(value not in encoded for value in ("other-user-run", "private@", "secret-value", "secret-slot", "script-slot"))
    else:
        raise AssertionError("denied account must be blocked")
    assert ask.call_count == 1
    print("PASS: typed account blocker survives Scout outcome without credential/foreign identity disclosure or replay")


if __name__ == "__main__":
    main()
