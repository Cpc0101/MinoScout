"""Authoring progress counts semantic facts, never screenshot bytes or verdicts."""
import hashlib
import json
import math


def fingerprint(facts):
    if not isinstance(facts, dict) or not facts or len(facts) > 32:
        raise ValueError('investigation_facts_invalid')
    def valid(value, depth=0):
        if depth > 4:
            return False
        if value is None or type(value) in {bool, int, str}:
            return type(value) is not str or len(value) <= 1000
        if type(value) is float:
            return math.isfinite(value)
        if isinstance(value, list):
            return len(value) <= 100 and all(valid(v, depth + 1) for v in value)
        if isinstance(value, dict):
            return len(value) <= 32 and all(isinstance(k, str) and len(k) <= 80 and valid(v, depth + 1) for k, v in value.items())
        return False
    if not valid(facts):
        raise ValueError('investigation_facts_invalid')
    blob = json.dumps(facts, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(blob.encode()) > 16384:
        raise ValueError('investigation_facts_too_large')
    return hashlib.sha256(blob.encode()).hexdigest()


class FragmentProgress:
    """Count unchanged recorded reads across debug fragments, not polling iterations."""
    def __init__(self):
        self.groups = {}

    def consume(self, case, outcome, *, first_serial, assertions):
        if (not case.authoring or case._debug_write_error or outcome.get('execution_started') == 'unknown'
                or outcome.get('status') == 'cancelled'
                or any(a.get('status') == 'fail' for a in assertions)
                or outcome.get('phase') in {'snapshot', 'static_check', 'load_code', 'source'}):
            return None
        # Producer records are immutable copies. Images, timestamps and user-supplied
        # names are not progress. A successful business assertion ends this probe.
        records = [r for r in case._result_observations.values()
                   if case._observations.get(r['observation_id'], {}).get('serial', 0) > first_serial]
        facts = []
        for record in records[-8:]:
            data = record['data']
            value = {k: data[k] for k in ('value', 'known', 'nodes', 'count', 'complete', 'truncated',
                     'structured', 'text', 'url', 'focused', 'environment', 'auth') if k in data}
            if not value:
                continue
            # Large hierarchies use a full canonical digest rather than a truncated
            # tree that could hide genuine changes.
            def semantic(value):
                if isinstance(value, dict):
                    return {k: semantic(v) for k, v in value.items() if k not in {'node_ref', 'observation_id', 'artifact_id', 'timestamp', 'ts', 'captured_at', 'image_base64', 'bounds', 'rect', 'x', 'y', 'width', 'height', 'center', 'polygon', 'backend_node_id', 'runtime_id'}}
                if isinstance(value, list):
                    return [semantic(v) for v in value]
                return value
            raw = json.dumps(semantic(value), sort_keys=True, separators=(',', ':'), default=str)
            facts.append((record['app'], hashlib.sha256(raw.encode()).hexdigest()))
        if not facts:
            return None
        native = case._observations[records[-1]['observation_id']]
        context = context_key(case, source_ref=case._failure_ref or native.get('source_ref', case._source_ref), identity=native.get('identity', {}))
        blocks = getattr(case, '_investigation_progress_blocks', None)
        if blocks is None:
            blocks = case._investigation_progress_blocks = {}
        if outcome.get('status') == 'completed' and assertions and all(a.get('status') == 'pass' for a in assertions) and not case._inconclusive_steps:
            self.groups.pop(context, None)
            blocks.pop(context, None)
            return None
        value = fingerprint({'reads': [list(fact) for fact in sorted(set(facts))]})
        previous = self.groups.get(context)
        streak = previous['streak'] + 1 if previous and previous['fingerprint'] == value else 0
        row = {'fingerprint': value, 'streak': streak, 'limit': 3,
               'request_id': outcome['request_id'], 'automatic': True}
        if context not in self.groups and len(self.groups) >= 1000:
            outcome.update(status='blocked', reason_code='investigation_budget_exhausted',
                           summary='调查上下文数量超过会话预算')
            return row
        self.groups[context] = row
        if case._recorder:
            case._recorder.append('investigation/progress', row)
        if streak == 0:
            blocks.pop(context, None)
        if streak >= row['limit']:
            blocks[context] = row
            outcome.update(investigation_reason_code='investigation_no_progress', investigation_progress=row,
                           next_action='read_new_facts_or_continue_independent_path')
            if outcome.get('status') != 'failed':
                outcome.update(status='blocked', reason_code='investigation_no_progress',
                               summary='连续调查未产生新增事实；保留原始断言，读取新事实或继续独立路径')
        return row



def context_key(case, *, source_ref=None, identity=None):
    reference = case._source_ref if source_ref is None else source_ref
    if reference not in case._source_roles:
        reference = ''
    accounts = {key: str(getattr(value, 'account_id', getattr(value, 'id', '')))
                for key, value in getattr(case, '_accounts_by_slot', {}).items()}
    return json.dumps([case.app_id, case.env, case._platform, case._sn, reference,
                       case._active_identity if identity is None else identity, accounts],
                      sort_keys=True, separators=(',', ':'))
