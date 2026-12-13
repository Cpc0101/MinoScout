"""Logical claims survive transport UUID changes; unresolved slots are not replayed."""
import hashlib
import json
import threading

_LOCK = threading.Lock()


def _pending(case):
    recorder = getattr(case, "_recorder", None)
    if recorder is None:
        return dict(getattr(case, "_account_claim_pending", {}))
    pending, cursor = {}, 0
    while True:
        page = recorder.store.events(recorder.task_id, recorder.attempt_id, after_seq=cursor, limit=1000,
                                     types=["account/claim_intent", "account/claim_response"])
        for event in page["items"]:
            data = event["payload"]
            if event["type"] == "account/claim_intent":
                pending[data["slot"]] = data
            else:
                for slot, intent in list(pending.items()):
                    if intent["claim_request_id"] == data["claim_request_id"]:
                        del pending[slot]
        if not page["has_more"]:
            return pending
        cursor = page["next_seq"]


def identify(case, slot):
    from mino_scout.runtime.script_contract import ScriptAbort
    with _LOCK:
        pending = _pending(case)
        if slot in pending:
            original = {key: pending[slot][key] for key in
                        ("claim_request_id", "outer_request_id", "claim_ordinal")}
            raise ScriptAbort("原账号认领结果未知；只读核对原标识，不另领账号",
                              reason_code="account_claim_reconcile_required", status="blocked",
                              details={"nexus_error": {**original, "outcome": "unknown"}})
        ordinal = getattr(case, "_account_claim_sequence", 0) + 1
        case._account_claim_sequence = ordinal
        outer = str(getattr(case, "_debug_request_id", "") or case.session_id)
        claim = hashlib.sha256(json.dumps([case.session_id, outer, ordinal],
                                          separators=(",", ":")).encode()).hexdigest()
        identity = {"claim_request_id": claim, "outer_request_id": outer, "claim_ordinal": ordinal}
        intent = {**identity, "slot": slot}
        recorder = getattr(case, "_recorder", None)
        if recorder is not None:
            # A failed local append prevents sending the allocation request.
            recorder.append("account/claim_intent", intent)
        else:
            pending[slot] = intent
            case._account_claim_pending = pending
        return identity


def received(case, identity, supported):
    with _LOCK:
        recorder = getattr(case, "_recorder", None)
        if recorder is not None:
            recorder.append("account/claim_response", {**identity, "receipt_supported": supported,
                                                     "outcome": "response_received"})
        else:
            case._account_claim_pending = {slot: item for slot, item in _pending(case).items()
                                           if item["claim_request_id"] != identity["claim_request_id"]}
