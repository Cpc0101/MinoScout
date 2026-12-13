"""Match frozen expectations to registered Scout observations and earlier actions."""
from copy import deepcopy
from mino_scout.server_comm.protocol import execution_digest


def bind_assertion(case, obligation, observation, checker, evidence):
    plan = (case._execution_contract or {}).get('verification_plan')
    if not plan or checker == 'on_page' or case._source_roles.get(case._source_ref) != 'check':
        return {}
    from mino_scout.runtime.script_contract import ScriptAbort
    item = next((r for r in plan['items'] if r['id'] == obligation), None)
    obj = evidence.get('_observed_object') or (observation or {}).get('object')
    if not item or not obj or obj != item['object']:
        raise ScriptAbort('观察对象／字段与冻结校验点不一致', reason_code='verification_object_mismatch', status='blocked')
    matched = []
    for trigger in item['triggers']:
        candidates = [a for a in case._successful_actions if
            a['source_ref'] == trigger['source_ref'] and a['app'] == trigger['app_key']
            and a['capability'] == trigger['capability'] and a.get('control', '') == trigger['control']
            and a.get('serial', 0) < observation.get('serial', 0)
            and (a['app'] != obj['app_key'] or a.get('identity', {}) == observation.get('identity', {}))]
        if not candidates:
            raise ScriptAbort('校验前未执行冻结的触发动作', reason_code='verification_trigger_missing', status='blocked')
        matched.append({**trigger, 'serial': candidates[-1]['serial']})
    declared = set(case._knowledge_mapping.get(case._source_ref, []))
    if not set(item['knowledge_refs']) <= declared:
        raise ScriptAbort('校验点缺关键知识映射', reason_code='verification_knowledge_missing', status='blocked')
    context = (observation or {}).get('calibration_scope')
    if context is None and isinstance(evidence.get('actual'), dict):
        context = evidence['actual'].get('calibration_scope')
    calibration = {}
    if context is not None:
        keys = {'path_id', 'uncertainty', 'app_id', 'platform', 'environment', 'surface', 'build', 'role', 'tenant', 'locale', 'feature_flags_hash', 'inputs_hash'}
        if (not isinstance(context, dict) or set(context) != keys
                or any(not isinstance(v, str) or (k != 'surface' and not v) or len(v) > 256 for k, v in context.items())):
            raise ScriptAbort('校准条件观察不完整', reason_code='observation_insufficient', status='blocked')
        calibration = {'calibration_scope': deepcopy(context)}
    return {'verification_binding': {'plan_hash': execution_digest(plan), 'object': deepcopy(obj),
            'triggers': matched, 'observation_serial': observation['serial'], **calibration}, 'knowledge_refs': item['knowledge_refs']}
