"""Reachable Python imports plus conservative data dependencies, without imports."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import PurePosixPath


def dependency_snapshot(files, script_path):
    selected = {name for name in files if not name.endswith('.py') and not name.startswith('tests/')}
    pending = [script_path, 'pretest.py', 'posttest.py']
    parent = PurePosixPath(script_path).parent
    while str(parent) not in {'.', 'tests'}:
        pending.extend([str(parent / 'pretest.py'), str(parent / 'posttest.py')])
        parent = parent.parent
    sidecar = str(PurePosixPath(script_path).with_suffix('.yaml'))
    if sidecar in files:
        selected.add(sidecar)
    dynamic = False
    def add_module(module):
        parts = module.split('/')
        for n in range(1, len(parts) + 1):
            pending.append('/'.join(parts[:n]) + '/__init__.py')
        pending.extend([module + '.py', module + '/__init__.py'])
    while pending:
        name = pending.pop()
        if name not in files or name in selected:
            continue
        selected.add(name)
        try:
            tree = ast.parse(files[name], filename=name)
        except (SyntaxError, UnicodeError):
            dynamic = True
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add_module(alias.name.replace('.', '/'))
            elif isinstance(node, ast.ImportFrom):
                base = PurePosixPath(name).parent if node.level else PurePosixPath('.')
                for _ in range(max(0, node.level - 1)):
                    base = base.parent
                module = str(base / (node.module or '').replace('.', '/')).removeprefix('./')
                add_module(module)
                for alias in node.names:
                    if alias.name == '*':
                        dynamic = True
                    else:
                        add_module(module + '/' + alias.name)
            elif isinstance(node, ast.Call):
                attr = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', '')
                if attr in {'exec', 'eval', '__import__', 'import_module', 'spec_from_file_location', 'open', 'read_bytes', 'read_text'}:
                    dynamic = True
    if dynamic:
        selected = set(files)
    hashes = {name: hashlib.sha256(files[name]).hexdigest() for name in sorted(selected)}
    digest = hashlib.sha256(json.dumps(hashes, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return {name: files[name] for name in sorted(selected)}, hashes, digest


def _requirement_of(script_path):
    parts = PurePosixPath(script_path).parts
    return parts[1] if len(parts) >= 3 and parts[0] == 'tests' else ''


def _requirement_findings(files, requirement):
    """Check the whole requirement, not just the dispatched script's dependencies.

    Admission runs before any device action. A single script can be correct while
    its sibling scripts read another sheet, another full-table hash, or fork the
    same requirement into an environment-specific directory. Those failures are
    only visible across the requirement's files.
    """
    import ast
    import tempfile
    from dataclasses import asdict
    from pathlib import Path
    from mino_scout.runtime.requirement_scope import validate_requirement_scope
    prefix = f'tests/{requirement}/'
    sources = {name: data for name, data in files.items()
               if name.startswith(prefix) and name.endswith('.py') and not name.endswith('/__init__.py')}
    if not sources:
        return []
    with tempfile.TemporaryDirectory(prefix='mino-requirement-') as folder:
        snapshot = Path(folder)
        trees = {}
        for name, data in sources.items():
            target = snapshot / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            try:
                trees[target] = ast.parse(data.decode('utf-8'), filename=name)
            except (SyntaxError, UnicodeError):
                continue
        return [asdict(h) for h in validate_requirement_scope(snapshot, trees, requirement=requirement)]


def admission_check(root, script_path, *, files=None):
    import tempfile
    from dataclasses import asdict
    from pathlib import Path
    from mino_scout.runtime.workspaces import source_snapshot
    from mino_scout.runtime.script_check import check_repo
    if files is None:
        files, _, _ = source_snapshot(root)
    selected, hashes, digest = dependency_snapshot(files, script_path)
    with tempfile.TemporaryDirectory(prefix='mino-admission-') as folder:
        snapshot = Path(folder)
        for name, data in selected.items():
            target = snapshot / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        from mino_scout.runtime.probe_contract import is_probe
        auxiliary = is_probe(files[script_path].decode('utf-8')) and not script_path.startswith('tests/')
        findings = [asdict(h) for h in check_repo(snapshot, require_cases=not auxiliary)]
    requirement = _requirement_of(script_path)
    if requirement:
        seen = {(h['path'], h['line'], h['code'], h['text'], h['severity']) for h in findings}
        for finding in _requirement_findings(files, requirement):
            key = (finding['path'], finding['line'], finding['code'], finding['text'], finding['severity'])
            if key not in seen:
                seen.add(key)
                findings.append(finding)
    from mino_scout.runtime.dynamic_account_proof import audited_source
    return {'checker': 'scout_static.v1', 'scope_hash': digest, 'file_hashes': hashes,
            'requeue_audited_source': audited_source(selected),
            'requirement': requirement,
            'passed': not any(h['severity'] != 'info' for h in findings), 'findings': findings[:100]}
