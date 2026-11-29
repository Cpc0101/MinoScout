"""Frozen admission and runtime evidence; input literals are never observations."""
from __future__ import annotations

import ast
from copy import deepcopy

from mino_scout.server_comm.protocol import execution_digest, expectation_obligations, validate_case_execution_contract


def reject(message, reason):
    from mino_scout.runtime.script_exec import ScriptAbort
    raise ScriptAbort(message, reason_code=reason, status='blocked', details={'phase': 'admission', 'execution_started': 'no'})


def bind(case, payload):
    try:
        contract = validate_case_execution_contract(getattr(payload, 'execution_contract', {}))
    except (ValueError, TypeError) as exc:
        reject(str(exc), 'execution_contract_invalid')
    if not contract:
        reject('正式执行缺冻结原文、提交、目标和知识契约', 'execution_contract_required')
    target = contract['target']
    expected = {'app_id': case.app_id, 'platform': case._platform, 'environment': case.env,
                'package': str(case._hint.get('package') or ''), 'sn': case._sn, 'build': case._expected_build,
                'surface': str(case._hint.get('surface') or case._hint.get('target_surface') or '')}
    if contract['script_commit'] != payload.revision or contract['inputs_hash'] != execution_digest(payload.inputs or {}) or target != expected:
        reject('派单目标、输入或代码提交与冻结契约不一致', 'execution_contract_mismatch')
    case._execution_contract = contract
    case._contract_hash = execution_digest(contract)


def bind_source(case):
    snapshot = case._source_snapshot
    raw = (snapshot.get('source') or {}).get('text')
    contract = case._execution_contract
    if contract:
        if raw is None:
            reject('旧原文快照缺 source.text，无法证明与锁定原文一致', 'source_text_snapshot_required')
        if raw != contract['source_text'] or execution_digest(raw) != contract['source_text_hash']:
            reject('原文已变化；重新读取并锁定范围后才能运行', 'source_text_mismatch')
    if raw:
        from mino_scout.runtime.script_source import _clauses, GROUPS
        if any([{k: v for k, v in row.items() if k != 'obligations'} for row in snapshot.get(key, [])] != _clauses(raw[key], prefix) for key, prefix in GROUPS.items()):
            reject('原文快照条目与原始单元格不一致', 'source_clause_mismatch')
        obligations = expectation_obligations(raw['expectations'])
    else:
        obligations = {}
        for row in snapshot.get('expectations', []):
            obligations.update(expectation_obligations(row['id'] + ': ' + row['text']))
    case._obligations = obligations
    for row in snapshot.get('expectations', []):
        row['obligations'] = deepcopy(obligations.get(row['id'], []))
    case._obligations_covered.clear()


def bind_knowledge(case, source):
    mapping = {}
    actions = {}
    declared = set()
    for node in ast.parse(source).body:
        names = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for name in ('CASE_KNOWLEDGE', 'CASE_ACTIONS'):
            if not any(isinstance(n, ast.Name) and n.id == name for n in names):
                continue
            if name in declared:
                reject(name + ' 重复声明', 'knowledge_mapping_invalid')
            declared.add(name)
            try:
                value = ast.literal_eval(node.value)
            except (TypeError, ValueError):
                reject(name + ' 必须是字面量映射', 'knowledge_mapping_invalid')
            if name == 'CASE_ACTIONS':
                actions = value
        if any(isinstance(n, ast.Name) and n.id == 'CASE_KNOWLEDGE' for n in names):
            if mapping:
                reject('CASE_KNOWLEDGE 重复声明', 'knowledge_mapping_invalid')
            try:
                mapping = ast.literal_eval(node.value)
            except (TypeError, ValueError):
                reject('CASE_KNOWLEDGE 必须是原文条目到审核修订 ID 的字面量映射', 'knowledge_mapping_invalid')
    if not isinstance(mapping, dict) or any(not isinstance(ref, str) or ref not in case._source_clauses
            or not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids) for ref, ids in mapping.items()):
        reject('CASE_KNOWLEDGE 引用无效', 'knowledge_mapping_invalid')
    steps = {ref for ref, role in case._source_roles.items() if role == 'do'}
    if not isinstance(actions, dict) or any(ref not in steps or not isinstance(caps, list) or not caps
            or any(not isinstance(c, str) or not c for c in caps) for ref, caps in actions.items()):
        reject('CASE_ACTIONS 必须绑定原文操作和实际 Scout capability', 'action_mapping_invalid')
    if case._execution_contract and set(actions) != steps:
        reject('每条原文操作都需要 CASE_ACTIONS 覆盖映射', 'action_mapping_missing')
    case._action_mapping = actions
    knowledge = (case._execution_contract or {}).get('knowledge', {})
    available = {r['revision_id'] for r in knowledge.get('items', [])}
    mapped = {i for ids in mapping.values() for i in ids}
    if case._execution_contract and (not mapped <= available or not set(knowledge['required_refs']) <= mapped):
        reject('关键业务规则／人工纠正未绑定到具体原文步骤或断言', 'knowledge_mapping_missing')
    case._knowledge_mapping = mapping
    case._knowledge_used.clear()


def evidence(case):
    if not case._execution_contract:
        return {}
    knowledge = case._execution_contract['knowledge']
    atom_counts = dict(total=0, **dict.fromkeys(('pass', 'fail', 'unknown', 'not_run'), 0))
    for ref, parts in case._obligations.items():
        for part in parts:
            rows = [r for r in case._assertions if r.get('source_ref') == ref
                    and r.get('obligation') == part['id'] and r.get('assertion_kind') == 'business']
            statuses = {r['status'] for r in rows}
            status = ('fail' if 'fail' in statuses else 'unknown' if statuses - {'pass', 'fail'}
                      else 'pass' if rows else 'not_run')
            atom_counts['total'] += 1
            atom_counts[status] += 1
    return {'contract': 'case_evidence.v1', 'contract_hash': case._contract_hash,
            'source_text_hash': case._execution_contract['source_text_hash'],
            'script_commit': case._execution_contract['script_commit'],
            'admission': {k: deepcopy(case._admission[k]) for k in ('checker', 'scope_hash', 'passed') if k in case._admission},
            'atom_counts': atom_counts,
            'obligations': {'expected': sum(len(v) for v in case._obligations.values()),
                            'missing': sorted({r['id'] for rows in case._obligations.values() for r in rows} - case._obligations_covered)},
            'knowledge': {'required_refs': knowledge['required_refs'], 'used_refs': sorted(case._knowledge_used)},
            'tested_build': case._tested_build}
