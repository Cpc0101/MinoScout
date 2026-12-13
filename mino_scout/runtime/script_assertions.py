"""Resolve registered signals and bind business assertions to the current observation."""
from __future__ import annotations

from copy import deepcopy
import uuid

from mino_scout.runtime import script_evidence
from mino_scout.runtime.script_contract import ActionResult, ScriptAbort


def observed_result(case, result, path):
    if id(result) not in case._result_observations or case._result_observations[id(result)]['result'] is not result:
        raise ScriptAbort('只能从本次真实读取的 ActionResult 提取事实', reason_code='observation_required', status='blocked')
    record = case._result_observations[id(result)]
    current = deepcopy(record['data'])
    for part in str(path).split('.'):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise ScriptAbort('真实读取缺该字段', reason_code='fact_unavailable', status='blocked')
    signal = ActionResult(ok=True, status='pass', summary='已绑定真实观察字段', data={'value': current, 'known': current is not None})
    obj = deepcopy(record.get('object'))
    if obj and path != 'value':
        obj['field'] = str(path)
    case._result_observations[id(signal)] = {**record, 'result': signal, 'data': deepcopy(signal.data), 'object': obj}
    return signal


def resolve_signal(case, signal):
    record = case._result_observations.get(id(signal))
    if not record or record['result'] is not signal:
        raise ScriptAbort('业务断言必须绑定 app.observe 或 nexus.observed 的真实观察', reason_code='observation_required', status='blocked')
    obs = case._observations.get(record['observation_id'])
    if not obs or not obs['valid']:
        raise ScriptAbort('观察已经过期，写操作后重新读取', reason_code='observation_stale', status='blocked')
    if record['data'].get('known') is not True:
        raise ScriptAbort('观察不足，不能判通过', reason_code='observation_insufficient', status='blocked')
    return deepcopy(record['data'].get('value')), record


def record_assertion(case, checker: str, status: str, evidence: dict):
    observation = case._observations.get(evidence.get('observation_id', ''))
    if status in {'pass', 'accepted', 'fail'} and (not observation or not observation['valid']
            or evidence.get('app') and observation['app'] != evidence['app']):
        raise ScriptAbort('断言缺有效的本次应用观察', reason_code='observation_required', status='blocked')
    obligations = case._obligations.get(case._source_ref, [])
    obligation = case._obligation or (obligations[0]['id'] if len(obligations) == 1 else '')
    if case._source_roles.get(case._source_ref) == 'check' and checker != 'on_page' and not obligation:
        raise ScriptAbort('复合预期必须逐项声明 check(..., obligation=...)', reason_code='obligation_required', status='blocked')
    from mino_scout.runtime.verification_plan import bind_assertion
    binding = bind_assertion(case, obligation, observation, checker, evidence)
    evidence.pop('_observed_object', None)
    row = {"assertion_id": "assert_" + uuid.uuid4().hex, "checker": checker, "status": status,
           "source_ref": case._source_ref, "source_hash": case._source_hash, "step_id": case._step_id,
           "title": str(case._step or ""), "role": case._role,
           "assertion_kind": "page_identity" if checker == "on_page" else "business", "obligation": obligation,
           "knowledge_refs": case._knowledge_mapping.get(case._source_ref, []),
           **case._active_identity, **evidence, **binding}
    if status in {'pass', 'fail'} and checker != 'on_page' and binding:
        case._knowledge_used.update(binding['knowledge_refs'])
    if status == 'pass' and checker != 'on_page' and obligation:
        case._obligations_covered.add(obligation)
    script_evidence.append_assertion(case, row)
    if status not in {"pass", "accepted"}:
        case._latched_error = case._latched_error or ScriptAbort(str(evidence.get("message") or "断言未通过"),
            reason_code=str(evidence.get("reason_code") or "assertion_failed"), status="blocked" if status == "unknown" else "fail")
    return row
