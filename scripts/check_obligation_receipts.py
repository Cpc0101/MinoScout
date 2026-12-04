"""Local-only integration: synthetic Scout records, no business UI or network."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardening_fixture import patch_source
from hardening_fixture import SOURCE, PREFIX, prepare, record
from mino_scout.runtime import script_exec, script_source
from mino_scout.runtime.records import RecordStore
from mino_scout.runtime.obligation_receipts import project
from mino_scout.runtime.secret_redaction import remember


def main():
    with tempfile.TemporaryDirectory(prefix='mino-obligation-index-') as tmp:
        os.environ['MINO_SCOUT_DEV_HOME'] = tmp + '/scout'
        root = Path(tmp) / 'repo'
        prepare(root)
        source = {**SOURCE, 'expectations': '\n'.join(f'E{i}: READY is displayed' for i in range(1, 61))}
        body = PREFIX + ''.join(f"    with case.nexus.check('Read readiness {i}', source_ref='E{i}'):\n        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)\n" for i in range(1, 61))
        store = RecordStore(Path(tmp) / 'records')
        core, payload, _ = record(store, root, source, body=body)
        with patch_source(return_value={'complete': True, 'table': [[source[k] for k in ('case_id', 'preconditions', 'steps', 'expectations')]]}):
            result = script_exec.run(core, payload, root, deadline=time.monotonic() + 15, stop=threading.Event())
        assert result['status'] == 'pass', result
        summary = store.finish(payload.task_id, payload.attempt_id, result)
        assert len(summary['test_report']['items']) == 50 and summary['test_report']['items_truncated']
        atoms = summary['execution_evidence']['obligation_results']
        assert len(atoms) == 60 and all(a['status'] == 'pass' and a['observation_id'] for a in atoms)
        export = '/tmp/feedback-obligation-fixture.json'
        Path(export).write_text(json.dumps({'payload': vars(payload), 'summary': summary}, default=str))
        remember('private-test-secret')
        assertions = [{'source_ref': 'E1', 'assertion_kind': 'business', 'status': 'fail', 'expected': 'private-test-secret', 'actual': 'private-test-secret', 'observation_id': 'o1'},
                      {'source_ref': 'E1', 'assertion_kind': 'business', 'status': 'pass', 'actual': True, 'observation_id': 'o2'},
                      {'source_ref': 'E2', 'assertion_kind': 'page_identity', 'status': 'pass'}]
        rows = project({'E1':[{'id':'E1','text':'first'}], 'E2':[{'id':'E2','text':'second'}]}, assertions)
        assert rows[0]['status'] == 'fail' and rows[1]['status'] == 'not_run'
        assert 'private-test-secret' not in json.dumps(rows)
        print('PASS: 60 actual synthetic Scout checks retain full evidence beyond 50-row report; failure latch, page-only exclusion and secret redaction')
        print(export)

if __name__ == '__main__':
    main()
