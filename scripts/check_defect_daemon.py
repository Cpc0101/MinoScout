"""Start the authenticated Scout outbox worker over an isolated persisted record root."""
import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mino_scout.server_comm.script_records import ScriptRecords
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.defect_writeback import DefectOutbox
from mino_scout.server_comm import protocol as P


def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--records',required=True); parser.add_argument('--task',required=True)
    parser.add_argument('--owner',required=True); parser.add_argument('--count',type=int,required=True); args=parser.parse_args()
    def coordinate(request, timeout):
        assert request.capability_id == 'defect.coordinate'
        issue = request.params['issue']
        return P.Result(run_id=request.run_id, step_idx=request.step_idx, status=P.EventStatus.PASS,
            data={'contract':'defect_creation.v1','claim_id':'a'*64,'can_create':not bool(issue),
                  'issue':issue,'state':'published' if issue else 'claimed'})
    manager=ScriptRecords(SimpleNamespace(nexus_call=coordinate),RecordStore(Path(args.records)),args.owner,'isolated-daemon-verification', origin='http://127.0.0.1:50101')
    try:
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            rows=DefectOutbox(args.owner).list(args.task)
            if len(rows)==args.count and all(row['state']=='synced' for row in rows):
                # Wait for the running flush to release its OS lock before shutdown.
                with DefectOutbox(args.owner).db() as db: assert db.execute('SELECT COUNT(*) FROM jobs WHERE state != "synced"').fetchone()[0]==0
                print(json.dumps({'ok':True,'daemon':'ScriptRecords._postrun_loop','synced':len(rows)})); return
            time.sleep(.05)
        raise RuntimeError('authenticated outbox daemon did not reconcile persisted jobs')
    finally:
        manager.close(); manager._postrun_worker.join(10)
        if manager._postrun_worker.is_alive(): raise RuntimeError('outbox daemon did not stop')


if __name__=='__main__':main()
