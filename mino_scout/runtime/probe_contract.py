"""Explicit auxiliary code is executable in debug, never a formal case verdict."""
import ast


def is_probe(source):
    tree = ast.parse(source)
    values = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == 'RUN_PURPOSE' for t in node.targets)
              and isinstance(node.value, ast.Constant)]
    return values == ['probe']


def signals(outcome, assertions, *, source_mapping, evidence_count):
    counts = {key: sum(a.get('status') == key for a in assertions) for key in ('pass', 'fail', 'unknown')}
    return {'execution_kind': 'debug', 'formal_case_verdict': None,
            'result_semantics': 'auxiliary_probe' if outcome.get('auxiliary_probe') or not source_mapping else 'case_debug_only',
            'execution_signals': {'dispatch_accepted': 1, 'debug_completed': int(outcome.get('status') == 'completed'),
                                  'evidence_available': evidence_count, 'assertions_judged': counts['pass'] + counts['fail'],
                                  'assertion_counts': counts, 'source_mapping_present': bool(source_mapping),
                                  'formal_case_verdicts': 0, 'source_writeback_verified': 0}}
