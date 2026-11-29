"""One bounded evidence index for every frozen expectation atom."""
from mino_scout.runtime.secret_redaction import sanitize


def project(obligations, assertions):
    from mino_scout.runtime.business_report import _describe
    rows = []
    for ref, parts in obligations.items():
        for part in parts:
            checks = [r for r in assertions if r.get('source_ref') == ref
                      and r.get('assertion_kind') == 'business'
                      and (r.get('obligation') == part['id'] or len(parts) == 1 and not r.get('obligation'))]
            failed = [r for r in checks if r.get('status') == 'fail']
            unknown = [r for r in checks if r.get('status') not in {'pass', 'fail'}]
            chosen = (failed or unknown or checks)
            check = chosen[0] if failed or unknown else chosen[-1] if chosen else {}
            status = 'fail' if failed else 'unknown' if unknown else 'pass' if checks else 'not_run'
            expected, actual = _describe(sanitize(check)) if check else (part['text'], '尚未执行到该校验点')
            rows.append({'id': part['id'], 'source_ref': ref, 'text': part['text'], 'status': status,
                         'expected': sanitize(expected)[:800], 'actual': sanitize(actual)[:800],
                         **{key: str(check.get(key) or '')[:200] for key in
                            ('observation_id', 'artifact_id', 'checker', 'assertion_id', 'reason_code')},
                         'assertion_count': len(checks), 'verification_binding': sanitize(check.get('verification_binding', {})),
                         'knowledge_refs': list(check.get('knowledge_refs', []))})
    return rows
