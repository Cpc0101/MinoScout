#!/usr/bin/env python3
"""Note contracts with disposable Scout records; no device or network access."""
import sys
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.note_payload import note_payload
from mino_scout.runtime.records import RecordStore, Recorder
from mino_scout.runtime.script_exec import Case, ScriptAbort
from mino_scout.server_comm.callbacks import note

def rejected(fields, reason, message="probe"):
    try:
        note_payload(message, fields)
    except ValueError as exc:
        assert str(exc) == reason, (str(exc), reason)
    else:
        raise AssertionError("invalid note accepted")


def contract():
    data = {"create": {"editing": True, "url": "/checkout"},
            "billing": {"rows": [{"fee": "0.00", "eta": [7, 12]}, {}]},
            "long": "x" * 1800, "many": list(range(60)), "final_editing": True}
    copied = note_payload("probe", data)
    assert copied["fields"] == data and copied["fields"] is not data
    copied["fields"]["billing"]["rows"][0]["eta"].append(99)
    assert data["billing"]["rows"][0]["eta"] == [7, 12]
    for bad in [float("nan"), float("inf"), object(), (1, 2), {1: "bad"}, "\ud800"]:
        rejected({"data": bad}, "note_data_invalid")
    overhead = len(json.dumps({"text": "probe", "fields": {"data": ""}}, separators=(",", ":")).encode())
    boundary = "x" * (65536 - overhead)
    assert note_payload("probe", {"data": boundary})["fields"]["data"] == boundary
    rejected({"data": boundary + "x"}, "note_payload_too_large")
    rejected({"data": "汉" * 22000}, "note_payload_too_large")
    rejected({"data": "\\" * 33000}, "note_payload_too_large")
    rejected({}, "note_message_too_large", "m" * 501)
    assert len(note_payload("m" * 500, {})["text"]) == 500
    rejected({"status": "pass"}, "note_reserved_field")
    deep = {}; current = deep
    for _ in range(9):
        current["nested"] = {}; current = current["nested"]
    rejected(deep, "note_depth_exceeded")
    cyclic = []; cyclic.append(cyclic)
    rejected({"data": cyclic}, "note_depth_exceeded")
    safe = note_payload("probe", {"data": {"token": "secret", "nested": [{"client_secret": "secret"}], "value": 1}})
    assert safe["fields"]["data"] == {"token": "[REDACTED]", "nested": [{"client_secret": "[REDACTED]"}], "value": 1}
    return data


def main():
    data = contract()
    with tempfile.TemporaryDirectory(prefix="mino-note-") as folder:
        store = RecordStore(Path(folder))
        store.create("task", "attempt", {}, "hash")
        case = object.__new__(Case)
        case._guard = lambda: None
        case._recorder = Recorder(store, "task", "attempt")
        case._source_ref = "S1"; case._source_hash = "hash"; case._step_id = "step"
        note(case, "probe", **data)
        row = [r for r in store.events("task", "attempt")["items"] if r["type"] == "script/note"][0]
        assert row["payload"]["fields"] == data
        before = store.status("task", "attempt")["last_event_seq"]
        try:
            note(case, "probe", data=object())
        except ScriptAbort as exc:
            assert exc.reason_code == "note_data_invalid" and exc.status == "blocked"
        else:
            raise AssertionError("invalid evidence persisted")
        assert store.status("task", "attempt")["last_event_seq"] == before
    calls = []
    case = SimpleNamespace(_guard=lambda: None, _callback=lambda *args: calls.append(args))
    note(case, text="probe", **data)
    assert calls[0][1]["fields"] == data
    assert calls[0][1]["op"] == "note"
    print("PASS: nested JSON, long strings/lists, detached copies, bounds/types/cycles, redaction, durable record, callback envelope, no partial writes")


if __name__ == "__main__":
    main()
