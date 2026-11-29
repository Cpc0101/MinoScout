"""Immutable local Allure sources and reports. Nexus receives references, never files."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from mino_scout.runtime.records import identifier, scrub, TERMINAL
from mino_scout.runtime.asset_cache import AssetCache

ALLURE_VERSION = '3.33.0'
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_REPORT_BYTES = 256 * 1024 * 1024


def _json(value):
    return json.dumps(scrub(value), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _time(value):
    return int(datetime.fromisoformat(value).timestamp() * 1000) if value else 0


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _isolated_html(html):
    text = html.decode('utf-8')
    head = re.search(r'<head(?:\s[^>]*)?>', text, re.IGNORECASE)
    if head is None:
        raise ValueError('allure_document_head_missing')
    # The renderer enables analytics unconditionally. Remove both loader and init.
    text = re.sub(r'<script\b[^>]*src=["\']https://www\.googletagmanager\.com/[^"\']*["\'][^>]*>.*?</script\s*>', '', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<script\b[^>]*>\s*window\.dataLayer\s*=.*?</script\s*>', '', text, flags=re.IGNORECASE | re.DOTALL)
    head = re.search(r'<head(?:\s[^>]*)?>', text, re.IGNORECASE)
    adapter = """<meta data-mino-report-sandbox="v2" http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' data: blob:; style-src 'unsafe-inline' data:; img-src data: blob:; font-src data:; connect-src data: blob:; worker-src blob:; media-src data: blob:; frame-src data: blob:; base-uri 'none'; form-action 'none'">
<script>(()=>{const storage=()=>{const data=new Map();return {get length(){return data.size},key(i){return Array.from(data.keys())[i]??null},getItem(k){return data.get(String(k))??null},setItem(k,v){data.set(String(k),String(v))},removeItem(k){data.delete(String(k))},clear(){data.clear()}}};for(const key of ['localStorage','sessionStorage'])Object.defineProperty(window,key,{value:storage(),configurable:false});})();</script>"""
    return (text[:head.end()] + adapter + text[head.end():]).encode('utf-8')


def result_status(summary):
    status = summary.get('status')
    report = summary.get('test_report') or {}
    if status == 'pass' and not summary.get('accepted_differences'):
        return 'passed'
    if status in {'cancelled', 'skipped'}:
        return 'skipped'
    if status == 'fail' and ((summary.get('assertions') or {}).get('fail', 0) > 0 or summary.get('reason_code') == 'assertion_failed'
                             or report.get('attribution') == 'suspected_product'):
        return 'failed'
    return 'broken'


class AllureReports:
    def __init__(self, owner, *, root=None):
        self.owner = owner
        self.root = Path(root) if root else AssetCache(owner).root / 'reports'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = AssetCache(owner, root=self.root / '.locks')

    def _path(self, report_id):
        path = self.root / identifier(report_id)
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError('report_path_invalid')
        return path

    def source(self, store, task_id, attempt_id):
        with self._lock.locked():
            return self._source(store, task_id, attempt_id)

    def _source(self, store, task_id, attempt_id):
        summary = store.status(task_id, attempt_id)
        if summary.get('owner_user_id') != self.owner:
            raise PermissionError('record_owner_mismatch')
        if not summary.get('sealed'):
            raise ValueError('report_source_not_sealed')
        meta = store.metadata(task_id, attempt_id)
        unit = meta.get('execution_unit_id')
        if not isinstance(unit, str) or not unit or len(unit) > 160:
            raise ValueError('report_source_execution_identity_missing')
        # New sources are rebuilt from original records; legacy archives stay immutable.
        report_id = 'source_v2_' + _sha(_json([task_id, attempt_id]))
        folder = self._path(report_id)
        receipt = folder / 'manifest.json'
        if receipt.is_file():
            manifest = json.loads(receipt.read_bytes())
            archive = folder / 'source.zip'
            if not archive.is_file() or archive.is_symlink() or archive.stat().st_size != manifest['size_bytes'] or _sha(archive.read_bytes()) != manifest['sha256']:
                raise ValueError('report_source_integrity_failed')
            return manifest
        with store._db(task_id) as db:
            events = [dict(seq=row['seq'], ts=row['timestamp'], type=row['type'], data=json.loads(row['data']))
                      for row in db.execute('SELECT * FROM events WHERE attempt_id=? ORDER BY seq', (attempt_id,))]
            artifacts = [dict(row) for row in db.execute('SELECT * FROM artifacts WHERE attempt_id=? ORDER BY artifact_id', (attempt_id,))]
        result_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, report_id))
        environment = meta.get('environment') or {}
        identity = [environment.get('project_id'), summary['case_id'], summary.get('script_path'),
                    summary.get('platform'), environment.get('env'), environment.get('env_surface'),
                    meta.get('matrix_variant_id', ''), meta.get('inputs') or {}]
        result = {'uuid': result_uuid, 'historyId': _sha(_json(identity)),
                  'testCaseId': _sha(_json(identity[:3])), 'name': summary['case_id'],
                  'fullName': str(summary.get('script_path') or summary['case_id']),
                  'status': result_status(summary), 'stage': 'finished',
                  'start': _time(summary.get('started_at') or summary.get('created_at')),
                  'stop': _time(summary.get('finished_at')), 'steps': [], 'attachments': [],
                  'statusDetails': {'message': str(summary.get('summary') or ''),
                                    'trace': str(summary.get('reason_code') or ''),
                                    'known': False, 'muted': False},
                  'parameters': [{'name': key, 'value': str(scrub(value))}
                                 for key, value in [('platform', summary.get('platform', '')),
                                                    ('environment', environment.get('env', '')),
                                                    ('matrix', meta.get('matrix_variant_id', ''))]],
                  'labels': [{'name': name, 'value': str(value)} for name, value in [
                      ('suite', environment.get('project_id') or 'Mino'), ('parentSuite', environment.get('app_key') or 'Mino'),
                      ('framework', 'MinoScout'), ('language', 'python'), ('host', summary.get('node_id') or ''),
                      ('caseId', summary['case_id']), ('taskId', task_id), ('attemptId', attempt_id),
                      ('executionUnitId', meta.get('execution_unit_id', '')), ('matrixVariantId', meta.get('matrix_variant_id', '')),
                      ('sessionId', summary.get('session_id', '')),
                      ('sourceHash', summary.get('source_hash') or ''), ('scriptCommit', summary.get('revision') or ''),
                      ('runPurpose', summary.get('run_purpose') or 'unclassified')]], 'links': []}
        steps = {}
        for event in events:
            data = event['data']
            step_id = data.get('step_id')
            if event['type'] == 'node/enter':
                step = {'name': f"{data.get('role', '')}: {data.get('title', data.get('number', ''))}",
                        'status': 'passed', 'stage': 'running', 'start': int(event['ts'] * 1000),
                        'steps': [], 'attachments': [], 'parameters': []}
                steps[step_id] = step
                result['steps'].append(step)
            elif event['type'] == 'assertion/result':
                status = {'pass': 'passed', 'fail': 'failed'}.get(data.get('status'), 'broken')
                assertion = {'name': str(data.get('checker') or 'assertion'), 'status': status, 'stage': 'finished',
                             'start': int(event['ts'] * 1000), 'stop': int(event['ts'] * 1000),
                             'parameters': [{'name': 'expected', 'value': _json(data.get('expected')).decode()},
                                            {'name': 'actual', 'value': _json(data.get('actual')).decode()},
                                            {'name': 'source_ref', 'value': str(data.get('source_ref') or '')}],
                             'statusDetails': {'message': str(data.get('message') or data.get('reason_code') or '')}}
                if step_id in steps:
                    steps[step_id]['steps'].append(assertion)
                    if status != 'passed':
                        steps[step_id]['status'] = status
                else:
                    result['steps'].append(assertion)
            elif event['type'] == 'node/leave' and step_id in steps:
                steps[step_id].update(stage='finished', stop=int(event['ts'] * 1000))
                if data.get('error'):
                    steps[step_id]['status'] = 'broken' if steps[step_id]['status'] == 'passed' else steps[step_id]['status']
        for step in result['steps']:
            if step.get('stage') != 'finished':
                step.update(stage='finished', stop=result['stop'], status='broken')
        files = {result_uuid + '-events.json': _json(events), result_uuid + '-source.json': _json(meta.get('source_snapshot') or {}),
                 result_uuid + '-business.json': _json(summary.get('test_report') or {})}
        result['attachments'].extend({'name': name, 'source': filename, 'type': 'application/json'}
                                     for name, filename in [('执行事件', result_uuid + '-events.json'),
                                                            ('用例原文', result_uuid + '-source.json'),
                                                            ('业务断言', result_uuid + '-business.json')])
        size = sum(map(len, files.values()))
        if size > MAX_SOURCE_BYTES:
            raise ValueError('report_source_too_large')
        for artifact in artifacts:
            size += artifact['size']
            if size > MAX_SOURCE_BYTES:
                raise ValueError('report_source_too_large')
            path = store._folder(task_id) / artifact['filename']
            if path.is_symlink() or not path.resolve().is_relative_to(store._folder(task_id).resolve()):
                raise ValueError('report_artifact_path_invalid')
            raw = path.read_bytes()
            if _sha(raw) != artifact['sha256']:
                raise ValueError('report_artifact_integrity_failed')
            filename = artifact['artifact_id'] + '-attachment'
            files[filename] = raw
            result['attachments'].append({'name': artifact['artifact_id'], 'source': filename, 'type': artifact['mime']})
        files[result_uuid + '-result.json'] = _json(result)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            for name, raw in files.items():
                bundle.writestr(name, raw)
        data = archive.getvalue()
        manifest = {'report_id': report_id, 'task_id': task_id, 'attempt_id': attempt_id,
                    'session_id': summary['session_id'], 'sha256': _sha(data), 'size_bytes': len(data),
                    'location': 'scout_library', 'kind': 'allure_source', 'sealed': True, 'source_contract_version': 2}
        _atomic(folder / 'source.zip', data)
        _atomic(receipt, _json(manifest))
        return manifest

    def read(self, report_id, filename, offset=0, length=262144):
        if filename not in {'source.zip', 'report.zip', 'index.html', 'manifest.json'}:
            raise ValueError('report_file_invalid')
        if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= 524288:
            raise ValueError('report_chunk_invalid')
        path = self._path(report_id) / filename
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError('report_not_found')
        size = path.stat().st_size
        with path.open('rb') as file:
            file.seek(offset)
            data = file.read(length)
        return {'report_id': report_id, 'filename': filename, 'offset': offset, 'total_size': size,
                'data_base64': base64.b64encode(data).decode(), 'bytes_read': len(data), 'eof': offset + len(data) >= size}

    def stage(self, report_id, source_id, *, offset, data_base64, sha256, size_bytes):
        with self._lock.locked():
            return self._stage(report_id, source_id, offset=offset, data_base64=data_base64, sha256=sha256, size_bytes=size_bytes)

    def _stage(self, report_id, source_id, *, offset, data_base64, sha256, size_bytes):
        identifier(source_id)
        if not isinstance(sha256, str) or len(sha256) != 64 or any(c not in '0123456789abcdef' for c in sha256):
            raise ValueError('report_source_digest_invalid')
        if type(size_bytes) is not int or not 1 <= size_bytes <= MAX_SOURCE_BYTES or type(offset) is not int or not 0 <= offset <= size_bytes:
            raise ValueError('report_source_size_invalid')
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (ValueError, TypeError):
            raise ValueError('report_chunk_invalid') from None
        if not data or len(data) > 524288 or offset + len(data) > size_bytes:
            raise ValueError('report_chunk_invalid')
        folder = self._path(report_id)
        target = folder / 'sources' / (source_id + '.zip')
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.is_symlink():
            raise ValueError('report_path_invalid')
        current = target.stat().st_size if target.exists() else 0
        if (folder / 'manifest.json').exists():
            if current != size_bytes or _sha(target.read_bytes()) != sha256:
                raise ValueError('report_sealed')
        if offset < current:
            with target.open('rb') as file:
                file.seek(offset)
                if file.read(len(data)) != data:
                    raise ValueError('report_import_conflict')
        elif offset == current:
            with target.open('ab') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        else:
            raise ValueError('report_import_offset_invalid')
        completed = target.stat().st_size == size_bytes
        if completed and _sha(target.read_bytes()) != sha256:
            raise ValueError('report_source_integrity_failed')
        if completed:
            _atomic(target.with_suffix('.json'), _json({'sha256': sha256, 'size_bytes': size_bytes}))
        return {'report_id': report_id, 'source_id': source_id, 'complete': completed}

    def build(self, report_id, *, task_id, expected, sources, command=None):
        with self._lock.locked():
            return self._build(report_id, task_id=task_id, expected=expected, sources=sources, command=command)

    def _build(self, report_id, *, task_id, expected, sources, command=None):
        if not isinstance(expected, list) or not expected or len(expected) > 10000:
            raise ValueError('report_expected_invalid')
        units, attempts = set(), {}
        for row in expected:
            if not isinstance(row, dict) or not row.get('execution_unit_id') or not row.get('case_id'):
                raise ValueError('report_expected_invalid')
            for key in ('execution_unit_id', 'case_id', 'attempt_id', 'matrix_variant_id'):
                if not isinstance(row.get(key, ''), str) or len(row.get(key, '')) > 160:
                    raise ValueError('report_expected_invalid')
            if row['execution_unit_id'] in units or row.get('attempt_id') and row['attempt_id'] in attempts:
                raise ValueError('report_expected_duplicate')
            units.add(row['execution_unit_id'])
            if row.get('attempt_id'):
                attempts[row['attempt_id']] = row
        if not isinstance(sources, list) or any(not isinstance(item, str) for item in sources) or len(sources) > 10000 or len(set(sources)) != len(sources):
            raise ValueError('report_sources_invalid')
        folder = self._path(report_id)
        binding = _sha(_json(['allure_library.v2', task_id, expected, sources]))
        manifest_path = folder / 'manifest.json'
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_bytes())
            if manifest['binding'] != binding:
                raise ValueError('report_binding_conflict')
            for filename, prefix in (('index.html', 'html'), ('report.zip', 'archive')):
                path = folder / filename
                if not path.is_file() or path.is_symlink() or path.stat().st_size != manifest[prefix + '_size_bytes'] or _sha(path.read_bytes()) != manifest[prefix + '_sha256']:
                    raise ValueError('report_integrity_failed')
            return manifest
        results = folder / 'allure-results'
        if results.is_symlink():
            raise ValueError('report_path_invalid')
        if results.exists():
            shutil.rmtree(results)
        results.mkdir(parents=True, exist_ok=True, mode=0o700)
        actual = set()
        total_bytes = 0
        for source_id in sources:
            identifier(source_id)
            archive = folder / 'sources' / (source_id + '.zip')
            receipt = archive.with_suffix('.json')
            if not receipt.is_file() or not archive.is_file():
                raise ValueError('report_source_incomplete')
            if _sha(archive.read_bytes()) != json.loads(receipt.read_bytes())['sha256']:
                raise ValueError('report_source_integrity_failed')
            with zipfile.ZipFile(archive) as bundle:
                entries = bundle.infolist()
                if sum(entry.filename.endswith('-result.json') for entry in entries) != 1:
                    raise ValueError('report_source_result_count_invalid')
                seen = set()
                for entry in bundle.infolist():
                    name = entry.filename
                    if '/' in name or '\\' in name or name.startswith('.') or name in seen or entry.is_dir():
                        raise ValueError('report_archive_invalid')
                    identifier(name)
                    seen.add(name)
                    total_bytes += entry.file_size
                    if total_bytes > MAX_REPORT_BYTES:
                        raise ValueError('report_too_large')
                    raw = bundle.read(entry)
                    path = results / name
                    if path.exists() and path.read_bytes() != raw:
                        raise ValueError('report_result_conflict')
                    _atomic(path, raw)
                    if name.endswith('-result.json'):
                        result = json.loads(raw)
                        labels = {row['name']: row['value'] for row in result.get('labels', [])}
                        if labels.get('taskId') != task_id:
                            raise ValueError('report_source_task_mismatch')
                        attempt = labels.get('attemptId')
                        expected_row = attempts.get(attempt)
                        if not expected_row or attempt in actual or labels.get('caseId') != expected_row['case_id'] or labels.get('executionUnitId') != expected_row['execution_unit_id'] or labels.get('matrixVariantId', '') != expected_row.get('matrix_variant_id', ''):
                            raise ValueError('report_source_execution_mismatch')
                        pending = [result]
                        names = {entry.filename for entry in entries}
                        while pending:
                            step = pending.pop()
                            if any(item.get('source') not in names for item in step.get('attachments', [])):
                                raise ValueError('report_attachment_missing')
                            pending.extend(step.get('steps', []))
                        actual.add(attempt)
        missing = []
        for row in expected:
            if not isinstance(row, dict) or not row.get('execution_unit_id') or not row.get('case_id'):
                raise ValueError('report_expected_invalid')
            if row.get('attempt_id') and row['attempt_id'] in actual:
                continue
            missing.append(row['execution_unit_id'])
            result_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, report_id + ':' + row['execution_unit_id']))
            status = 'skipped' if row.get('status') in {'skipped', 'cancelled'} else 'broken'
            result = {'uuid': result_uuid, 'name': row['case_id'], 'fullName': row['case_id'], 'status': status,
                      'stage': 'finished', 'start': 0, 'stop': 0,
                      'statusDetails': {'message': '未执行或原节点证据不可用；未使用服务端摘要代替核验'},
                      'labels': [{'name': 'suite', 'value': 'Mino'}, {'name': 'executionUnitId', 'value': row['execution_unit_id']}],
                      'parameters': [{'name': 'matrix', 'value': str(row.get('matrix_variant_id') or '')}]}
            _atomic(results / (result_uuid + '-result.json'), _json(result))
        from mino_scout.runtime.testing_settings import TestingSettings
        settings = TestingSettings(self.owner).get()['report']
        command = list(command or settings.get('command') or self.renderer_command())
        if not command or any(not isinstance(item, str) or not item for item in command):
            raise ValueError('allure_renderer_missing')
        try:
            renderer_version = subprocess.check_output([*command, '--version'], timeout=10).decode().strip()
        except (OSError, subprocess.SubprocessError):
            raise ValueError('allure_renderer_missing') from None
        if renderer_version != ALLURE_VERSION:
            raise ValueError('allure_renderer_version_mismatch')
        config = folder / 'allurerc.json'
        rendered_path = folder / 'rendered'
        if rendered_path.is_symlink():
            raise ValueError('report_path_invalid')
        if rendered_path.exists():
            shutil.rmtree(rendered_path)
        _atomic(config, _json({'name': task_id, 'output': str(rendered_path),
                              'plugins': {'awesome': {'options': {'singleFile': True}}}}))
        try:
            rendered = subprocess.run([*command, 'generate', str(results), '--config', str(config)],
                                      capture_output=True, timeout=180, check=False)
        except FileNotFoundError:
            raise ValueError('allure_renderer_missing') from None
        except subprocess.TimeoutExpired:
            raise ValueError('allure_render_timeout') from None
        if rendered.returncode:
            raise ValueError('allure_render_failed')
        htmls = list((folder / 'rendered').rglob('index.html'))
        if len(htmls) != 1:
            raise ValueError('allure_single_file_missing')
        html = _isolated_html(htmls[0].read_bytes())
        if len(html) > MAX_REPORT_BYTES:
            raise ValueError('report_too_large')
        _atomic(folder / 'index.html', html)
        archive_path = folder / 'report.zip'
        temporary_archive = folder / ('report.' + uuid.uuid4().hex + '.tmp')
        try:
            with zipfile.ZipFile(temporary_archive, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(folder / 'index.html', 'index.html')
                for path in sorted(results.iterdir()):
                    archive.write(path, 'allure-results/' + path.name)
            if temporary_archive.stat().st_size > MAX_REPORT_BYTES:
                raise ValueError('report_too_large')
            with temporary_archive.open('rb') as file:
                os.fsync(file.fileno())
            temporary_archive.replace(archive_path)
        finally:
            temporary_archive.unlink(missing_ok=True)
        manifest = {'report_id': report_id, 'task_id': task_id, 'binding': binding, 'location': 'scout_library',
                    'kind': 'allure_report', 'allure_version': ALLURE_VERSION, 'sealed': True,
                    'expected_count': len(expected), 'missing_units': missing, 'source_count': len(sources),
                    'html_sha256': _sha(html), 'html_size_bytes': len(html),
                    'archive_sha256': _sha(archive_path.read_bytes()), 'archive_size_bytes': archive_path.stat().st_size}
        _atomic(manifest_path, _json(manifest))
        return manifest

    @staticmethod
    def renderer_command():
        from mino_scout.config import config_dir
        local = config_dir() / 'runtimes' / 'allure' / 'node_modules' / 'allure' / 'cli.js'
        node = shutil.which('node')
        if local.is_file() and node:
            return [node, str(local)]
        executable = shutil.which('allure')
        return [executable] if executable else []

    @staticmethod
    def install_renderer(*, root=None):
        from mino_scout.config import config_dir
        target = Path(root or config_dir() / 'runtimes' / 'allure')
        npm = shutil.which('npm')
        node = shutil.which('node')
        if not npm or not node:
            raise ValueError('allure_node_runtime_missing')
        version = subprocess.check_output([node, '--version'], timeout=10).decode().strip().lstrip('v').split('.')
        if tuple(map(int, version[:3])) < (22, 18, 0):
            raise ValueError('allure_node_runtime_too_old')
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = AssetCache('allure-renderer', root=target.parent / '.renderer-locks')
        entry = target / 'node_modules' / 'allure' / 'cli.js'
        def valid(path):
            if not path.is_file():
                return False
            try:
                return subprocess.check_output([node, str(path), '--version'], timeout=10).decode().strip() == ALLURE_VERSION
            except (OSError, subprocess.SubprocessError):
                return False
        with lock.locked():
            if target.is_symlink():
                raise ValueError('allure_runtime_path_invalid')
            if not valid(entry):
                staged = Path(tempfile.mkdtemp(prefix='allure-install-', dir=target.parent))
                backup = target.with_name(target.name + '.previous-' + uuid.uuid4().hex)
                try:
                    subprocess.run([npm, 'install', '--prefix', str(staged), '--no-audit', '--no-fund',
                                    'allure@' + ALLURE_VERSION], check=True, timeout=300, capture_output=True)
                    if not valid(staged / 'node_modules' / 'allure' / 'cli.js'):
                        raise ValueError('allure_renderer_version_mismatch')
                    if target.exists():
                        target.replace(backup)
                    try:
                        staged.replace(target)
                    except BaseException:
                        if backup.exists():
                            backup.replace(target)
                        raise
                    shutil.rmtree(backup, ignore_errors=True)
                finally:
                    shutil.rmtree(staged, ignore_errors=True)
        return {'allure_version': ALLURE_VERSION, 'command': [node, str(entry)]}
