"""Evidence-based defect publication with a durable, owner-local reconciliation outbox."""
from __future__ import annotations
import hashlib
import json
import sqlite3
import threading
import base64
import os
import time
import uuid
import zipfile
from pathlib import Path
from contextlib import contextmanager
from urllib.parse import quote, urlsplit
from copy import deepcopy

import httpx

from mino_scout.runtime.asset_cache import AssetCache
from mino_scout.runtime.records import scrub
from mino_scout.runtime.testing_settings import TestingSettings

_LOCK = threading.RLock()


def validate_profiles(profiles):
    if not isinstance(profiles, dict) or len(profiles) > 20:
        raise ValueError('defect_profiles_invalid')
    for name, profile in profiles.items():
        if not isinstance(name, str) or not name or not isinstance(profile, dict):
            raise ValueError('defect_profile_invalid')
        required = {'provider', 'base_url', 'project_key', 'enabled'}
        allowed = required | {'issue_type', 'fields', 'username', 'token', 'plugin_id', 'plugin_secret',
                              'user_key', 'work_item_type', 'template_id', 'description_field', 'attachment_field', 'browse_url'}
        if set(profile) - allowed or not required <= set(profile) or type(profile['enabled']) is not bool:
            raise ValueError('defect_profile_invalid')
        parsed = urlsplit(profile['base_url'])
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('defect_profile_url_invalid')
        if profile['provider'] not in {'jira', 'meego'} or not isinstance(profile['project_key'], str) or not profile['project_key']:
            raise ValueError('defect_profile_invalid')
        if profile['provider'] == 'jira' and not all(isinstance(profile.get(k), str) and profile[k] for k in ('username', 'token', 'issue_type')):
            raise ValueError('jira_profile_incomplete')
        if profile['provider'] == 'meego' and (not all(isinstance(profile.get(k), str) and profile[k] for k in ('plugin_id', 'plugin_secret', 'user_key', 'work_item_type'))
                                                or type(profile.get('template_id')) is not int or profile['template_id'] < 1):
            raise ValueError('meego_profile_incomplete')
        if profile['provider'] == 'meego' and not isinstance(profile.get('attachment_field'), str):
            raise ValueError('meego_attachment_field_required')
        if profile.get('browse_url'):
            link = urlsplit(profile['browse_url'])
            if link.scheme not in {'http', 'https'} or not link.hostname or link.username or link.password:
                raise ValueError('defect_browse_url_invalid')
        if not isinstance(profile.get('fields', {}), dict):
            raise ValueError('defect_profile_fields_invalid')


def draft(store, task_id, attempt_id):
    summary = store.status(task_id, attempt_id)
    meta = store.metadata(task_id, attempt_id)
    if not summary.get('sealed') or summary['status'] != 'fail' or summary.get('run_purpose') not in {'regression', 'verification'} or (meta.get('source_context') or {}).get('purpose') == 'prepare':
        return None
    with store._db(task_id) as db:
        assertions = [json.loads(row[0]) for row in db.execute("SELECT data FROM events WHERE attempt_id=? AND type='assertion/result' ORDER BY seq", (attempt_id,))]
    failed = [row for row in assertions if row.get('status') == 'fail' and row.get('assertion_kind') == 'business' and row.get('observation_id')]
    if not failed:
        return None
    failure = failed[0]
    environment = meta.get('environment') or {}
    identity = {key: environment.get(key, '') for key in ('project_id', 'app_id', 'env', 'surface')}
    identity.update(case_id=summary['case_id'], platform=summary.get('platform'), source_ref=failure.get('source_ref'),
                    checker=failure.get('checker'), expected=failure.get('expected'), reason_code=summary.get('reason_code'))
    fingerprint = hashlib.sha256(json.dumps(scrub(identity), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    marker = 'MINO:' + task_id + ':' + attempt_id
    source = meta.get('source_snapshot') or {}
    value = {'fingerprint': fingerprint, 'occurrence': marker, 'task_id': task_id, 'attempt_id': attempt_id,
             'case_id': summary['case_id'], 'title': f"{summary['case_id']} — {failure.get('title') or failure.get('checker')}",
             'classification': 'suspected_product', 'environment': identity, 'revision': summary.get('revision'),
             'tested_build': summary.get('tested_build'), 'preconditions': source.get('preconditions', []),
             'steps': source.get('steps', []), 'expected': failure.get('expected'), 'actual': failure.get('actual'),
             'matrix_variant_id': meta.get('matrix_variant_id', ''),
             'execution_unit_id': meta.get('execution_unit_id', ''),
             'observation_id': failure['observation_id'], 'source_hash': summary.get('source_hash'),
             'summary': summary.get('summary'), 'source_record': {'node_id': summary.get('node_id'), 'session_id': summary.get('session_id')}}
    return scrub(value)


def _description(value):
    sections = [('复现编号', value['occurrence']), ('判定', value['classification']), ('前置条件', value['preconditions']),
                ('复现步骤', value['steps']), ('预期', value['expected']), ('实际', value['actual']),
                ('环境与输入分组', {**value['environment'], 'matrix_variant_id': value.get('matrix_variant_id', '')}), ('构建', value['tested_build']), ('脚本提交', value['revision']),
                ('原文哈希', value['source_hash']), ('观察编号', value['observation_id']), ('执行记录', value['source_record'])]
    return '\n\n'.join(name + '\n' + (item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True))
                        for name, item in sections)


def _adf(text):
    return {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [{'type': 'text', 'text': line or ' '}]} for line in text.splitlines()]}


class PublicationError(RuntimeError):
    def __init__(self, code, *, uncertain=False, retry_after=0):
        self.uncertain = uncertain
        self.retry_after = retry_after
        super().__init__(code)


def _reply(client, method, path, *, readonly=False, **options):
    write = method != 'GET' and not readonly
    try:
        with client.stream(method, path, **options) as response:
            if response.status_code == 429:
                raw = response.headers.get('Retry-After', '')
                try:
                    delay = float(raw)
                except ValueError:
                    try:
                        from email.utils import parsedate_to_datetime
                        delay = parsedate_to_datetime(raw).timestamp() - time.time()
                    except (ValueError, TypeError, OverflowError):
                        delay = 60
                import math
                delay = min(86400, max(1, delay)) if math.isfinite(delay) else 60
                raise PublicationError('defect_rate_limited', retry_after=delay)
            if response.status_code >= 500 or response.status_code == 408:
                raise PublicationError('defect_server_error', uncertain=write)
            if response.status_code not in {200, 201, 204}:
                raise PublicationError('defect_http_' + str(response.status_code))
            chunks, size = [], 0
            for block in response.iter_bytes():
                size += len(block)
                if size > 4 * 1024 * 1024:
                    raise PublicationError('defect_reply_too_large', uncertain=write)
                chunks.append(block)
            content = b''.join(chunks)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise PublicationError('defect_connection_failed') from None
    except httpx.HTTPError:
        raise PublicationError('defect_write_unknown' if write else 'defect_read_failed', uncertain=write) from None
    try:
        return json.loads(content) if content else {}
    except ValueError:
        raise PublicationError('defect_reply_invalid', uncertain=write) from None


def _destination(profile):
    keys = ('provider', 'base_url', 'project_key', 'issue_type', 'work_item_type', 'template_id', 'attachment_field')
    return hashlib.sha256(json.dumps({k: profile.get(k) for k in keys}, sort_keys=True).encode()).hexdigest()


def creation_destination(profile):
    keys = ('provider', 'base_url', 'project_key', 'issue_type', 'work_item_type')
    identity = {k: profile.get(k) for k in keys}
    identity['base_url'] = str(identity['base_url']).rstrip('/')
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


class Jira:
    def __init__(self, profile):
        self.profile = profile
        self.client = httpx.Client(base_url=profile['base_url'].rstrip('/'), auth=(profile['username'], profile['token']),
                                   timeout=30, follow_redirects=False, trust_env=False)

    def call(self, method, path, **options):
        return _reply(self.client, method, path, **options)

    def find(self, value):
        project = self.profile['project_key'].replace('\\', '\\\\').replace('"', '\\"')
        matches, token, seen = {}, '', set()
        for _ in range(100):
            body = {'jql': f'project = "{project}" AND labels = "mino-{value["fingerprint"]}"',
                    'fields': ['summary'], 'maxResults': 2}
            if token:
                body['nextPageToken'] = token
            result = self.call('POST', '/rest/api/3/search/jql', json=body, readonly=True)
            items = result.get('issues')
            if not isinstance(items, list) or any(not isinstance(row, dict) or not isinstance(row.get('key'), str) or not row['key'] for row in items):
                raise PublicationError('jira_search_contract_invalid')
            for row in items:
                matches[row['key']] = row
            if len(matches) > 1:
                raise PublicationError('defect_duplicate_detected')
            token = result.get('nextPageToken')
            if not token:
                if result.get('isLast') is False:
                    raise PublicationError('defect_search_incomplete')
                return next(iter(matches), '')
            if not isinstance(token, str) or len(token) > 4096:
                raise PublicationError('jira_search_contract_invalid')
            if token in seen:
                raise PublicationError('defect_search_incomplete')
            seen.add(token)
        raise PublicationError('defect_search_incomplete')

    def create(self, value):
        fields = deepcopy(self.profile.get('fields', {}))
        fields.update(project={'key': self.profile['project_key']}, issuetype={'id': self.profile['issue_type']} if self.profile['issue_type'].isdigit() else {'name': self.profile['issue_type']},
                      summary=value['title'][:240], description=_adf(_description(value)), labels=['mino-' + value['fingerprint']])
        response = self.call('POST', '/rest/api/3/issue', json={'fields': fields})
        if not isinstance(response.get('key'), str) or not response['key']:
            raise PublicationError('jira_create_receipt_missing', uncertain=True)
        return response['key']

    def has_occurrence(self, issue, marker):
        start = 0
        for _ in range(100):
            result = self.call('GET', '/rest/api/3/issue/' + quote(issue, safe='') + '/comment', params={'startAt': start, 'maxResults': 100})
            rows = result.get('comments')
            if not isinstance(rows, list) or type(result.get('total')) is not int:
                raise PublicationError('jira_comments_contract_invalid')
            if any(marker in json.dumps(row.get('body'), ensure_ascii=False) for row in rows):
                return True
            start += len(rows)
            if start >= result['total']:
                return False
            if not rows:
                break
        raise PublicationError('defect_comments_incomplete')

    def append(self, issue, value):
        if not self.has_occurrence(issue, value['occurrence']):
            self.call('POST', '/rest/api/3/issue/' + quote(issue, safe='') + '/comment', json={'body': _adf(_description(value))})

    def has_attachment(self, issue, name):
        result = self.call('GET', '/rest/api/3/issue/' + quote(issue, safe=''), params={'fields': 'attachment'})
        rows = (result.get('fields') or {}).get('attachment')
        if not isinstance(rows, list):
            raise PublicationError('jira_attachment_contract_invalid')
        return any(row.get('filename') == name for row in rows)

    def upload(self, issue, path):
        with path.open('rb') as file:
            self.call('POST', '/rest/api/3/issue/' + quote(issue, safe='') + '/attachments',
                      headers={'X-Atlassian-Token': 'no-check'}, files={'file': (path.name, file, 'application/zip')})
        if not self.has_attachment(issue, path.name):
            raise PublicationError('defect_attachment_receipt_missing', uncertain=True)

    def link(self, issue):
        return self.profile['base_url'].rstrip('/') + '/browse/' + quote(issue, safe='')

    def close(self):
        self.client.close()


def _meego_page_end(result, rows, page, requested_size):
    pagination = result.get('pagination')
    if pagination is None:
        return len(rows) < requested_size
    if not isinstance(pagination, dict) or type(pagination.get('total')) is not int or pagination['total'] < 0:
        raise PublicationError('meego_pagination_contract_invalid')
    size = pagination.get('page_size', requested_size)
    number = pagination.get('page_num', page)
    if type(size) is not int or not 1 <= size <= 1000 or type(number) is not int or number != page or len(rows) > size:
        raise PublicationError('meego_pagination_contract_invalid')
    if not rows and pagination['total'] > (page - 1) * size:
        raise PublicationError('defect_search_incomplete')
    return page * size >= pagination['total']


class Meego:
    def __init__(self, profile):
        self.profile = profile
        with httpx.Client(base_url=profile['base_url'].rstrip('/'), timeout=30, trust_env=False, follow_redirects=False) as auth:
            result = _reply(auth, 'POST', '/open_api/authen/plugin_token', readonly=True,
                            json={'plugin_id': profile['plugin_id'], 'plugin_secret': profile['plugin_secret'], 'type': 0})
        token = (result.get('data') or {}).get('token')
        if not isinstance(token, str) or not token:
            raise PublicationError('meego_authentication_failed')
        self.client = httpx.Client(base_url=profile['base_url'].rstrip('/'), headers={'X-PLUGIN-TOKEN': token, 'X-USER-KEY': profile['user_key']},
                                   timeout=30, follow_redirects=False, trust_env=False)
        self.prefix = '/open_api/' + quote(profile['project_key'], safe='') + '/work_item'

    def call(self, method, path, **options):
        write = method != 'GET' and not options.get('readonly', False)
        result = _reply(self.client, method, path, **options)
        if not isinstance(result, dict):
            raise PublicationError('meego_reply_invalid', uncertain=write)
        error = result.get('error') if isinstance(result.get('error'), dict) else {}
        if error.get('code', result.get('err_code', result.get('code', 0))) not in {0, '0', None}:
            raise PublicationError('meego_api_rejected')
        return result

    def find(self, value):
        marker = '[MINO:' + value['fingerprint'] + ']'
        matches, seen_pages = {}, set()
        for page in range(1, 101):
            result = self.call('POST', self.prefix + '/filter', json={'work_item_name': marker,
                               'work_item_type_keys': [self.profile['work_item_type']], 'page_num': page, 'page_size': 50}, readonly=True)
            rows = result.get('data')
            if not isinstance(rows, list) or any(not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] < 1 for row in rows):
                raise PublicationError('meego_search_contract_invalid')
            signature = tuple(row['id'] for row in rows)
            if signature and signature in seen_pages:
                raise PublicationError('defect_search_incomplete')
            seen_pages.add(signature)
            for row in rows:
                if marker in str(row.get('name') or ''):
                    matches[row['id']] = row
            if len(matches) > 1:
                raise PublicationError('defect_duplicate_detected')
            if _meego_page_end(result, rows, page, 50):
                return str(next(iter(matches))) if matches else ''
        raise PublicationError('defect_search_incomplete')

    def create(self, value):
        fields = [{'field_key': key, 'field_value': deepcopy(item)}
                  for key, item in self.profile.get('fields', {}).items()]
        if self.profile.get('description_field'):
            fields.append({'field_key': self.profile['description_field'], 'field_value': _description(value)})
        result = self.call('POST', self.prefix + '/create', json={'work_item_type_key': self.profile['work_item_type'],
            'name': '[MINO:' + value['fingerprint'] + '] ' + value['title'][:150], 'template_id': self.profile['template_id'], 'field_value_pairs': fields})
        issue = result.get('data')
        if type(issue) is not int or issue < 1:
            raise PublicationError('meego_create_receipt_missing', uncertain=True)
        return str(issue)

    def _item(self, issue):
        return self.prefix + '/' + quote(self.profile['work_item_type'], safe='') + '/' + quote(issue, safe='')

    def has_occurrence(self, issue, marker):
        for page in range(1, 101):
            result = self.call('GET', self._item(issue) + '/comments', params={'page_num': page, 'page_size': 100})
            rows = result.get('data')
            if not isinstance(rows, list):
                raise PublicationError('meego_comments_contract_invalid')
            if any(marker in str(row.get('content') or '') for row in rows):
                return True
            if _meego_page_end(result, rows, page, 100):
                return False
        raise PublicationError('defect_comments_incomplete')

    def append(self, issue, value):
        if not self.has_occurrence(issue, value['occurrence']):
            self.call('POST', self._item(issue) + '/comment/create', json={'content': _description(value)})

    def has_attachment(self, issue, name):
        field = self.profile['attachment_field']
        if not field:
            raise PublicationError('meego_attachment_field_required')
        result = self.call('POST', self.prefix + '/' + quote(self.profile['work_item_type'], safe='') + '/query',
                           json={'work_item_ids': [int(issue)], 'fields': [field]}, readonly=True)
        rows = result.get('data')
        if not isinstance(rows, list) or len(rows) != 1 or str(rows[0].get('id')) != issue:
            raise PublicationError('meego_attachment_contract_invalid')
        fields = rows[0].get('fields')
        if not isinstance(fields, list):
            raise PublicationError('meego_attachment_contract_invalid')
        values = [row.get('field_value') for row in fields if row.get('field_key') == field]
        if not values:
            raise PublicationError('meego_attachment_field_missing')
        def contains(value):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return False
            if isinstance(value, list):
                return any(contains(row) for row in value)
            if isinstance(value, dict):
                return value.get('name', value.get('file_name', value.get('filename'))) == name
            return False
        return any(contains(value) for value in values)

    def upload(self, issue, path):
        with path.open('rb') as file:
            self.call('POST', self._item(issue) + '/file/upload', data={'field_key': self.profile['attachment_field']},
                      files={'file': (path.name, file, 'application/zip')})
        if not self.has_attachment(issue, path.name):
            raise PublicationError('defect_attachment_receipt_missing', uncertain=True)

    def link(self, issue):
        # Meego deployment URLs are not inferable from the API hostname.
        base = self.profile.get('browse_url')
        return (base.rstrip('/') + '/' + quote(issue, safe='')) if base else ''

    def close(self):
        self.client.close()


_PROVIDERS = {'jira': Jira, 'meego': Meego}


class DefectOutbox:
    def __init__(self, owner, *, root=None):
        self.owner = owner
        self.root = Path(root or AssetCache(owner).root / 'defects')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / 'outbox.sqlite3'
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, profile TEXT NOT NULL, draft TEXT NOT NULL, state TEXT NOT NULL, issue TEXT NOT NULL DEFAULT "", link TEXT NOT NULL DEFAULT "", reason TEXT NOT NULL DEFAULT "")')
            columns = {row[1] for row in db.execute('PRAGMA table_info(jobs)')}
            for name, definition in {'destination': 'TEXT NOT NULL DEFAULT ""', 'evidence': 'TEXT NOT NULL DEFAULT ""',
                                     'evidence_sha': 'TEXT NOT NULL DEFAULT ""', 'checked_at': 'REAL NOT NULL DEFAULT 0', 'next_at': 'REAL NOT NULL DEFAULT 0'}.items():
                if name not in columns:
                    db.execute('ALTER TABLE jobs ADD COLUMN ' + name + ' ' + definition)
        os.chmod(self.path, 0o600)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, profile, value, *, destination='', evidence=None):
        key = hashlib.sha256((profile + ':' + value['occurrence']).encode()).hexdigest()
        path = Path(evidence) if evidence else None
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO jobs(id,profile,draft,state,destination,evidence,evidence_sha) VALUES(?,?,?,"pending",?,?,?)',
                       (key, profile, json.dumps(scrub(value), ensure_ascii=False), destination,
                        str(path.name) if path else '', hashlib.sha256(path.read_bytes()).hexdigest() if path else ''))
        return key

    def list(self, task_id):
        with self.db() as db:
            rows = db.execute("SELECT * FROM jobs WHERE json_extract(draft, '$.task_id')=? ORDER BY id", (task_id,))
            return [{**{key: row[key] for key in ('id', 'profile', 'state', 'issue', 'link', 'reason')},
                     'case_id': json.loads(row['draft'])['case_id'], 'attempt_id': json.loads(row['draft'])['attempt_id']}
                    for row in rows]

    def _update(self, key, **values):
        with self.db() as db:
            db.execute('UPDATE jobs SET ' + ','.join(name + '=?' for name in values) + ' WHERE id=?', (*values.values(), key))

    def flush(self, profiles, *, limit=100, stop=lambda: False, coordinate=None):
        validate_profiles(profiles)
        with AssetCache(self.owner, root=self.root / '_locks').locked():
            with self.db() as db:
                jobs = [dict(row) for row in db.execute('SELECT * FROM jobs WHERE state != "synced" AND next_at <= ? ORDER BY checked_at,id LIMIT ?', (time.time(), limit))]
            for job in jobs:
                if stop():
                    break
                self._update(job['id'], checked_at=time.time())
                profile = profiles.get(job['profile'])
                if not profile or not profile['enabled']:
                    continue
                if job['destination'] != _destination(profile):
                    self._update(job['id'], reason='defect_profile_destination_changed')
                    continue
                value, provider = json.loads(job['draft']), None
                phase = job['state']
                try:
                    provider = _PROVIDERS[profile['provider']](profile)
                    issue = job['issue'] or provider.find(value)
                    if not issue and phase in {'creating', 'unknown'}:
                        self._update(job['id'], reason='defect_create_not_yet_observed')
                        continue
                    if not issue and coordinate is not None:
                        claim = coordinate(job, value, profile, op='claim', issue='')
                        issue = claim['issue']
                        if not issue and not claim['can_create']:
                            raise PublicationError('defect_creation_claim_held', retry_after=20)
                    if not issue:
                        if stop():
                            break
                        phase = 'creating'
                        self._update(job['id'], state=phase)
                        issue = provider.create(value)
                    self._update(job['id'], issue=issue, link=provider.link(issue))
                    if coordinate is not None:
                        coordinate(job, value, profile, op='publish', issue=issue)
                    if job['state'] in {'creating', 'unknown'}:
                        job['state'] = 'pending'
                    if phase in {'commenting', 'comment_unknown'}:
                        if not provider.has_occurrence(issue, value['occurrence']):
                            self._update(job['id'], reason='defect_comment_not_yet_observed')
                            continue
                        job['state'] = 'pending'
                    else:
                        if stop():
                            break
                        phase = 'commenting'
                        self._update(job['id'], state=phase)
                        provider.append(issue, value)
                    if not job['evidence']:
                        raise PublicationError('defect_evidence_missing')
                    path = self.root / job['evidence']
                    if path.parent != self.root or path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != job['evidence_sha']:
                        raise PublicationError('defect_evidence_integrity_failed')
                    attached = provider.has_attachment(issue, path.name)
                    if not attached and job['state'] in {'attaching', 'attachment_unknown'}:
                        self._update(job['id'], state='attachment_unknown', reason='defect_attachment_not_yet_observed')
                        continue
                    if not attached:
                        if stop():
                            break
                        phase = 'attaching'
                        self._update(job['id'], state=phase)
                        provider.upload(issue, path)
                    self._update(job['id'], state='synced', reason='', next_at=0)
                except Exception as exc:
                    uncertain = getattr(exc, 'uncertain', False)
                    # Failed reconciliation must never erase an earlier uncertain write.
                    if job['state'] in {'creating', 'unknown', 'commenting', 'comment_unknown', 'attaching', 'attachment_unknown'}:
                        state = job['state']
                    elif uncertain:
                        state = {'creating': 'unknown', 'commenting': 'comment_unknown', 'attaching': 'attachment_unknown'}.get(phase, 'pending')
                    else:
                        state = 'pending'
                    self._update(job['id'], state=state, next_at=time.time() + getattr(exc, 'retry_after', 0), reason=str(exc)[:160] if isinstance(exc, PublicationError) else type(exc).__name__)
                finally:
                    if provider:
                        provider.close()


def evidence_bundle(store, outbox, value):
    key = hashlib.sha256(value['occurrence'].encode()).hexdigest()
    path = outbox.root / ('mino-evidence-' + key + '.zip')
    if path.is_file():
        return path
    temporary = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    try:
        with zipfile.ZipFile(temporary, 'x', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('failure.json', json.dumps(value, ensure_ascii=False, sort_keys=True))
            with store._db(value['task_id']) as db:
                rows = db.execute('SELECT artifact_id,mime,size,sha256 FROM artifacts WHERE attempt_id=? ORDER BY artifact_id', (value['attempt_id'],)).fetchall()
            size, included, omitted = 0, [], []
            for row in rows:
                if size + row['size'] > 16 * 1024 * 1024:
                    omitted.append({'artifact_id': row['artifact_id'], 'reason': 'evidence_bundle_size_limit'})
                    continue
                data, offset = bytearray(), 0
                while offset < row['size']:
                    chunk = store.read_artifact(value['task_id'], value['attempt_id'], row['artifact_id'], offset=offset)
                    block = base64.b64decode(chunk['data_base64'], validate=True)
                    if not block:
                        raise PublicationError('defect_evidence_incomplete')
                    data.extend(block)
                    offset += len(block)
                if offset != row['size'] or hashlib.sha256(data).hexdigest() != row['sha256']:
                    raise PublicationError('defect_evidence_integrity_failed')
                extension = {'image/png': '.png', 'image/jpeg': '.jpg', 'application/json': '.json'}.get(row['mime'], '.bin')
                name = 'artifacts/' + row['artifact_id'] + extension
                archive.writestr(name, data)
                included.append({'file': name, 'mime': row['mime'], 'sha256': row['sha256'], 'size_bytes': row['size']})
                size += row['size']
            archive.writestr('manifest.json', json.dumps({'included': included, 'omitted': omitted}, sort_keys=True))
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def enqueue_attempt(store, owner, task_id, attempt_id):
    summary = store.status(task_id, attempt_id)
    if summary['owner_user_id'] != owner:
        raise PermissionError('record_owner_mismatch')
    meta = store.metadata(task_id, attempt_id)
    if meta.get('testing_owner_user_id') and meta['testing_owner_user_id'] != owner:
        return
    profiles = TestingSettings(owner).get()['defect_profiles']
    enabled = {name: profile for name, profile in profiles.items() if profile['enabled']}
    if not enabled:
        return
    value = draft(store, task_id, attempt_id)
    if value:
        outbox = DefectOutbox(owner)
        evidence = evidence_bundle(store, outbox, value)
        for name, profile in enabled.items():
            outbox.enqueue(name, value, destination=_destination(profile), evidence=evidence)


def sync(store, owner, task_id, *, coordinate=None):
    for row in store.manifest(task_id)['attempts']:
        enqueue_attempt(store, owner, task_id, row['attempt_id'])
    outbox = DefectOutbox(owner)
    outbox.flush(TestingSettings(owner).get()['defect_profiles'], coordinate=coordinate)
    return {'task_id': task_id, 'items': outbox.list(task_id), 'location': 'scout_library'}


def recover_outbox(store, owner):
    from urllib.parse import unquote
    for folder in store._folders():
        if folder.is_symlink() or not (folder / 'records.sqlite3').is_file():
            continue
        task_id = unquote(folder.name)
        for row in store.manifest(task_id)['attempts']:
            if row['owner_user_id'] == owner and row.get('sealed') and row.get('status') == 'fail':
                enqueue_attempt(store, owner, task_id, row['attempt_id'])
