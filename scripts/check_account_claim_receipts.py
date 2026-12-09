#!/usr/bin/env python3
"""Offline SDK claim identity/fence checks using only a disposable record store."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.script_exec import ScriptAbort
from mino_scout.server_comm import account_claims, callbacks, nexus_link, protocol as P


def blocked(fn, code):
    try:
        fn()
    except ScriptAbort as exc:
        assert exc.reason_code == code, exc.reason_code
        return exc
    raise AssertionError("expected " + code)


def main():
    with tempfile.TemporaryDirectory(prefix="scout-account-claims-") as root:
        store = RecordStore(Path(root))
        store.create("task", "attempt", {}, "fixture")
        recorder = Recorder(store, "task", "attempt")
        captured = []
        def ask(request, timeout):
            captured.append(request)
            return P.Result(run_id=request.run_id, step_idx=request.step_idx, status="pass",
                            data={"id": "fixture-account", "slot": request.params["slot"]})
        case = SimpleNamespace(session_id="attempt", run_id="task", _debug_request_id="outer", _recorder=recorder,
            _source_snapshot={}, data=SimpleNamespace(inputs={}), _guard=lambda: None,
            _sn="webfixture", _platform="web", core=SimpleNamespace(node_id="node", nexus_call=ask))
        case._callback = lambda cap, params, timeout: nexus_link.call(case, cap, params, timeout)
        with patch.object(recorder, "append", side_effect=OSError("fixture append failed")):
            try:
                callbacks.account(case)
            except OSError:
                pass
            else:
                raise AssertionError("missing intent accepted")
        assert not captured
        case._account_claim_sequence = 0
        first, second = callbacks.account(case), callbacks.account(case)
        assert first.claim_request_id != second.claim_request_id
        assert first.claim_receipt_supported is False  # A legacy success is not a durable server receipt.
        assert [req.params["claim_ordinal"] for req in captured] == [1, 2]
        assert all(req.params["outer_request_id"] == "outer" for req in captured)
        def lost(request, timeout):
            captured.append(request)
            raise nexus_link.NexusCallbackError("nexus_timeout")
        case.core.nexus_call = lost
        failure = blocked(lambda: callbacks.account(case), "nexus_timeout")
        claim = failure.details["nexus_error"]["claim_request_id"]
        assert claim == captured[-1].params["claim_request_id"]
        restored = SimpleNamespace(**vars(case))
        restored._recorder = Recorder(RecordStore(Path(root)), "task", "attempt")
        restored._debug_request_id = "another-outer"
        count = len(captured)
        refused = blocked(lambda: callbacks.account(restored), "account_claim_reconcile_required")
        assert refused.details["nexus_error"]["claim_request_id"] == claim
        assert len(captured) == count
        independent = account_claims.identify(restored, "independent-slot")
        assert independent["claim_request_id"] != claim and independent["outer_request_id"] == "another-outer"
        assert set(account_claims._pending(restored)) == {"default", "independent-slot"}
        # The existing transport matcher ignores a late reply even if run/step match.
        request = captured[-1]
        class Pipe:
            def send(self, message):
                self.messages = [
                    {"callback_request_id": "stale-ipc-id", "reply": {"run_id": request.run_id, "step_idx": -1, "status": "pass", "data": {"stale": True}}},
                    {"callback_request_id": message["callback_request_id"], "reply": {"run_id": request.run_id, "step_idx": -1, "status": "pass", "data": {"current": True}}}]
            def poll(self, _timeout):
                return bool(self.messages)
            def recv(self):
                return self.messages.pop(0)
        assert nexus_link.pipe_call(Pipe(), request, 1).data == {"current": True}
        events = store.events("task", "attempt", types=["account/claim_intent", "account/claim_response"])["items"]
        assert not any("password" in str(event) or "otp" in str(event) for event in events)
    print("PASS durable pre-send identity, independent calls, legacy response, lost reply, restart/reconnect slot fence, late reply isolation; no network/device IO")


if __name__ == "__main__":
    main()
