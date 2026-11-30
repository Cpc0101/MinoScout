"""Persistent request index and bounded replay exports; no request is replayed here."""
import json
import re
import shlex
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from mino_scout.runtime.records import scrub

_SECRET = re.compile(r'password|secret|token|authorization|cookie|credential|otp|api.?key|card|cvc|cvv|^pan$|account.?number', re.I)


def redact(value):
    if isinstance(value, dict):
        return {str(k): '[REDACTED]' if _SECRET.search(str(k)) else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return scrub(value)


def safe_url(url):
    try:
        p = urlsplit(str(url))
        if p.scheme not in {'http', 'https'}:
            return '[UNAVAILABLE_URL]'
        host = p.hostname or ''
        if ':' in host:
            host = '[' + host + ']'
        if p.port:
            host += ':' + str(p.port)
        return scrub(urlunsplit((p.scheme, host, p.path, urlencode([(k, '[REDACTED]' if _SECRET.search(k) else v) for k, v in parse_qsl(p.query, keep_blank_values=True)]), '')))
    except ValueError:
        return '[UNAVAILABLE_URL]'


def request_data(request):
    body = getattr(request, 'post_data', None)
    if body is None and hasattr(request, 'content'):
        content = request.content
        body = content.decode('utf-8', errors='replace') if content else None
    truncated = bool(body and len(body.encode()) > 16384)
    parsed = None
    if body and not truncated:
        try:
            parsed = redact(json.loads(body))
        except ValueError:
            # Unstructured upload/form bodies can contain credentials or bytes.
            truncated = True
    headers = redact(dict(request.headers))
    if len(json.dumps(headers).encode()) > 16384:
        headers = {}
        truncated = True
    return {'method': str(request.method).upper(), 'url': safe_url(request.url),
            'headers': headers, 'body': parsed, 'body_omitted': truncated, 'body_present': body is not None}


def tables(db):
    db.execute('CREATE TABLE IF NOT EXISTS network_requests (attempt_id TEXT, request_id TEXT, seq INTEGER, data TEXT, PRIMARY KEY(attempt_id,request_id))')
    db.execute('CREATE INDEX IF NOT EXISTS network_request_cursor ON network_requests(attempt_id,seq)')


def update(db, attempt, seq, data):
    tables(db)
    old = db.execute('SELECT data FROM network_requests WHERE attempt_id=? AND request_id=?', (attempt, data['request_id'])).fetchone()
    row = {**(json.loads(old[0]) if old else {}), **redact(data)}
    db.execute('INSERT OR REPLACE INTO network_requests VALUES(?,?,?,?)', (attempt, data['request_id'], seq, json.dumps(row, ensure_ascii=False)))


def curl(row):
    if not str(row.get('url', '')).startswith(('http://', 'https://')) or not re.fullmatch('[A-Z]+', str(row.get('method', ''))) or row.get('body_omitted'):
        return None
    args = ['curl', '-sS', '-X', row['method'], row['url']]
    for k, value in row.get('headers', {}).items():
        if _SECRET.search(k) or k.lower() in {'host', 'content-length'}:
            continue
        args += ['-H', str(k)+': '+str(value)]
    if row.get('body_present') or row.get('body') is not None:
        args += ['--data-raw', json.dumps(row['body'], ensure_ascii=False, separators=(',', ':'))]
    return ' '.join(shlex.quote(x) for x in args)


def query(store, task, attempt, *, after_seq=0, limit=50, method='', url_contains='', status_code=None, phase=''):
    if type(after_seq) is not int or after_seq < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('network_query_invalid')
    if method not in {'', 'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'} or status_code is not None and (type(status_code) is not int or not 0 <= status_code <= 599):
        raise ValueError('network_query_invalid')
    if not isinstance(url_contains, str) or len(url_contains) > 2048 or not isinstance(phase, str) or len(phase) > 80:
        raise ValueError('network_query_invalid')
    with store._db(task) as db:
        db.execute("BEGIN")
        summary = store._summary(db, task, store._row(db, attempt))
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='network_requests'").fetchone()
        if not exists:
            return {'items': [], 'next_seq': after_seq, 'has_more': False, 'sealed': summary['sealed'], 'task_id': task, 'attempt_id': attempt, 'read_only': True}
        where, args = ['attempt_id=?', 'seq>?'], [attempt, after_seq]
        for field, value in [('method', method), ('status_code', status_code), ('phase', phase)]:
            if value is not None and value != '':
                where.append("json_extract(data,'$."+field+"')=?")
                args.append(value)
        if url_contains:
            where.append("instr(json_extract(data,'$.url'),?)>0")
            args.append(url_contains)
        rows = db.execute('SELECT seq,data FROM network_requests WHERE '+ ' AND '.join(where)+' ORDER BY seq LIMIT ?', (*args, limit+1)).fetchall()
        items, total, cursor = [], 0, after_seq
        for seq, raw in rows[:limit]:
            item = json.loads(raw)
            item['curl'] = curl(item)
            item['credentials_required'] = True
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if size > 180000:
                item = {k: v for k, v in item.items() if k not in {'headers', 'body', 'response_body', 'curl'}}
                item.update(details_omitted=True, curl=None)
                size = len(json.dumps(item, ensure_ascii=False).encode())
            if items and total + size > 180000:
                break
            total += size
            items.append(item)
            cursor = seq
        return {'items': items, 'next_seq': cursor, 'has_more': len(rows) > len(items),
                'sealed': summary['sealed'], 'task_id': task, 'attempt_id': attempt, 'read_only': True}
