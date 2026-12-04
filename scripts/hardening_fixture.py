"""Disposable Scout record fixture with synthetic device responses, never a real UI."""
from pathlib import Path
from types import SimpleNamespace
from mino_scout.runtime import script_exec
from mino_scout.runtime.records import Recorder
from mino_scout.server_comm import protocol as P

SOURCE = {'case_id': 'C1', 'preconditions': 'P1: Application is ready',
          'steps': 'S1: Open the application', 'expectations': 'E1: READY is displayed'}
BINDING = {'kind': 'feishu_sheet', 'url': 'https://offline.feishu.cn/sheets/TOKEN', 'sheet_id': 'offline',
           'range': 'A2:D2', 'case_id': 'C1', 'columns': {'case_id': 'A', 'preconditions': 'B', 'steps': 'C', 'expectations': 'D'}}
HEADER = "CASE_SOURCE = " + repr(BINDING) + "\nRUN_PURPOSE = 'regression'\nMODEL_POLICY = {'mode': 'off'}\nCASE_ACTIONS = {'S1': ['launch_app']}\n"
PREFIX = '''def run(case):
    app = case.init(case.config.sample)
    with case.nexus.prep('Verify readiness', source_ref='P1'):
        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)
    with case.nexus.do('Open the application', source_ref='S1'):
        app.launch()
'''
GOOD = PREFIX + '''    with case.nexus.check('Read readiness', source_ref='E1'):
        case.nexus.assert_equal(app.observe(field='text_present', text='READY'), True)
'''


def prepare(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'config.yaml').write_text('apps:\n  sample:\n    platform: android\n    app_id: fixture-app\n    package: com.example.fixture\n')
    (root / 'tests/REQ').mkdir(parents=True, exist_ok=True)


def write_source(root, body=GOOD, *, header=HEADER):
    path = 'tests/REQ/C1.py'
    (root / path).write_text(header + body, encoding='utf-8')
    return path


class Channel:
    def __init__(self, actual_build='1.0'):
        self.actual_build, self.writes = actual_build, []
    def supports(self, capability):
        return True
    def execute(self, event, ctx):
        if event.capability_id != 'get_app_version':
            self.writes.append(event.capability_id)
        return SimpleNamespace(status=P.EventStatus.PASS, summary='Synthetic response', executor_used='adb',
            raw_response={'version_name': self.actual_build} if event.capability_id == 'get_app_version' else
                {'execution': {'execution_started': 'yes', 'phase': 'completed'}})


def record(store, root, source=SOURCE, *, body=GOOD, header=HEADER, contract=True, build='', memories=None, sn='offline-phone'):
    import time
    path = write_source(root, body, header=header)
    ident = 'fixture' + str(time.time_ns())
    channel = Channel()
    payload = P.ScriptRun(run_id=ident, task_id=ident, session_id=ident, attempt_id=ident,
        owner_user_id='fixture', case_id='C1', sn=sn, platform='android', repo_url='https://example.invalid/repo',
        branch='', revision='a'*40, script_path=path, expected_build=build)
    payload.device_hint = {'env': 'test', 'app_id': 'fixture-app', 'app_key': 'sample', 'package': 'com.example.fixture', 'surface': ''}
    if contract:
        memories = memories or []
        payload.execution_contract = {'contract': 'case_execution.v1', 'workflow_id': 'fixture-workflow', 'source_read_id': 'fixture-read', 'source_content_hash': 'b'*64,
            'source_text': dict(source), 'source_text_hash': P.execution_digest(source), 'script_commit': payload.revision,
            'target': {'app_id':'fixture-app','platform':'android','environment':'test','surface':'','package':'com.example.fixture','build':build,'sn':payload.sn},
            'inputs_hash': P.execution_digest({}), 'environment_hash': 'e'*64,
            'knowledge': {'as_of':'2026-11-29T00:00:00+00:00','context_id':'','context_hash':P.execution_digest(memories),
                          'status':'checked','items':memories,'required_refs':[r['revision_id'] for r in memories if r['kind'] in {'correction','business_rule'}]}}
    meta = {key: getattr(payload,key) for key in ('task_id','attempt_id','run_id','session_id','case_id','sn','platform','owner_user_id','execution_kind','revision','script_path')}
    meta['node_id'] = 'offline'
    store.create(ident,ident,meta,ident)
    store.start(ident,ident)
    core = SimpleNamespace(node_id='offline',executors={'adb':channel},_recording=Recorder(store,ident,ident),
        _hierarchy_fields=lambda *args, **kwargs: (P.EventStatus.PASS, {'nodes':[{'text':'READY','visible':True,'enabled':True}], 'source':'synthetic', 'observation':{'truncated':False}}))
    return core,payload,channel


def patch_source(*, return_value):
    """Inject captured raw cells into the offline source-snapshot seam."""
    from unittest.mock import patch
    from mino_scout.runtime import script_source
    def frozen(binding, node_id, script_id, *, execution_contract=None):
        script_source.validate_binding(binding)
        keys = ('case_id', 'preconditions', 'steps', 'expectations')
        rows = return_value['table']
        matches = [row for row in rows if row[0] == binding['case_id']]
        if len(matches) != 1:
            raise ValueError('source_case_mismatch')
        raw = dict(zip(keys, matches[0]))
        return script_source.snapshot_source(binding, raw, script_id,
            source_read_id=(execution_contract or {}).get('source_read_id', 'fixture-read'),
            content_hash=(execution_contract or {}).get('source_content_hash', 'b'*64))
    return patch.object(script_source, 'fetch_source', side_effect=frozen)
