#!/usr/bin/env python3
"""Offline native source binding, runtime and debug regression; no provider IO."""
from copy import deepcopy
import ast
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from hardening_fixture import SOURCE, HEADER, GOOD, prepare, record
from mino_scout.runtime import script_source, script_exec as R
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.script_validation import validate_sources
from mino_scout.server_comm.protocol import execution_digest


def binding(raw=SOURCE):
    return {'kind':'native_snapshot','url':'https://example.invalid/original/source','case_id':raw['case_id'],
            'source_read_id':'fixture-read','content_sha256':'b'*64,
            'source_text':deepcopy(raw),'source_text_hash':execution_digest(raw)}


def header(value):
    return 'CASE_SOURCE = ' + repr(value) + '\n' + HEADER.split('\n', 1)[1]


def main():
    assert not hasattr(script_source, 'read_sheets')
    with tempfile.TemporaryDirectory(prefix='mino-native-source-') as tmp:
        root=Path(tmp)/'repo'; prepare(root); store=RecordStore(Path(tmp)/'records')
        native=binding();script_source.validate_binding(native)
        path=root/'tests/REQ/C1.py';path.write_text(header(native)+GOOD)
        # Static source checking does not import the script or contact providers.
        findings=validate_sources(root,{path:ast.parse(path.read_text())},require_cases=True)
        assert not [f for f in findings if f[-1]=='error'], findings
        debug=script_source.load_source(path,'offline')
        assert debug['source']['text']==SOURCE and debug['source']['source_read_id']=='fixture-read'
        from mino_scout.runtime.reuse_plan import build_plan
        receipt={'read_id':'fixture-read','content_hash':'b'*64,'units':['C1','C2']}
        reuse=build_plan(root,'test',requirement='REQ',scope='batch',source_receipt=receipt,selected=['C1'])
        assert reuse['ok'] and reuse['selected']==['C1'] and reuse['source']['expected_units']==['C1','C2'],reuse
        wrong=build_plan(root,'test',requirement='REQ',scope='batch',source_receipt={**receipt,'read_id':'different'},selected=['C1'])
        assert any(b['code']=='source_native_receipt_mismatch' for b in wrong['blockers']),wrong
        outcomes=[]
        with patch('socket.socket', side_effect=AssertionError('external IO forbidden')):
            for value, reason in [(native,''),({**native,'source_read_id':'other-read'},'source_native_receipt_mismatch'),
                                  ({**native,'source_text_hash':'0'*64},'source_native_text_hash_mismatch')]:
                core,payload,channel=record(store,root,header=header(value))
                result=R.run(core,payload,root,deadline=time.monotonic()+10,stop=threading.Event())
                assert result.get('reason_code','')==reason and result['status']==('blocked' if reason else 'pass'),result
                if reason:assert not channel.writes
                outcomes.append(reason or 'native_formal_snapshot')
            changed=binding({**SOURCE,'expectations':'E1: Different expected behavior'})
            core,payload,channel=record(store,root,header=header(changed))
            result=R.run(core,payload,root,deadline=time.monotonic()+10,stop=threading.Event())
            assert result['reason_code']=='source_text_mismatch' and not channel.writes,result
            outcomes.append('native_text_drift')
            core,payload,channel=record(store,root)
            result=R.run(core,payload,root,deadline=time.monotonic()+10,stop=threading.Event())
            assert result['status']=='pass',result
            outcomes.append('legacy_literal_uses_frozen_formal_source')
        path.write_text(HEADER+GOOD)
        try:script_source.load_source(path,'offline')
        except ValueError as exc:assert str(exc)=='source_agent_native_snapshot_required'
        else:raise AssertionError('Legacy debug tried provider execution')
        path.write_text(header(native)+GOOD)
        debug_core,payload,channel=record(store,root,header=header(native))
        payload.execution_kind='debug'
        case=R.Case(debug_core,payload,root,deadline=0,stop=threading.Event(),debug_source=header(native)+GOOD)
        case._bind_source(path)
        assert case._source_snapshot['source']['text']==SOURCE
        assert case._source_roles=={'P1':'prep','S1':'do','E1':'check'}
        # The captured source bytes, not later edits, determine a debug fragment.
        captured=path.read_text();path.write_text(header(binding({**SOURCE,'steps':'S1: Changed action'}))+GOOD)
        case._bind_source(path,source=captured)
        assert case._source_snapshot['source']['text']==SOURCE
        try:script_source.load_source(path,'offline',source=captured,sidecar=b'case_id: C1')
        except ValueError as exc:assert 'cannot coexist' in str(exc)
        else:raise AssertionError('Duplicate sidecar accepted')
        print('PASS: native AST, frozen formal/debug source, captured bytes, legacy fixed revision, receipt/hash/text mismatch and duplicate-source gates; provider IO=0')
        print(outcomes)

if __name__=='__main__':main()
