"""Character pages of one complete CLI document response, bound to its hash."""
import hashlib
import json

PAGE_OPTIONS = frozenset({'offset', 'max-chars', 'expected-content-hash'})


def page_options(options):
    offset, limit = options.get('offset', 0), options.get('max-chars', 4000)
    expected = options.get('expected-content-hash', '')
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 6000:
        raise ValueError('document_page_query_invalid')
    if not isinstance(expected, str) or (expected and (len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected))):
        raise ValueError('document_page_hash_invalid')
    if offset and not expected:
        raise ValueError('document_page_hash_required')
    return offset, limit, expected


def document_text(data, raw):
    current = data
    for _ in range(8):
        if isinstance(current, str):
            return current, 'text'
        if not isinstance(current, dict):
            break
        for key in ('markdown', 'content', 'text', 'document_content'):
            if isinstance(current.get(key), str):
                return current[key], 'text'
        current = current.get('data')
    if data is not None:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')), 'cli_json'
    return raw, 'text'


def document_page(data, raw, options):
    offset, limit, expected = page_options(options)
    text, fmt = document_text(data, raw)
    hashed = hashlib.sha256(text.encode('utf-8')).hexdigest()
    if expected and hashed != expected:
        return {'ok': False, 'status': 409, 'reason_code': 'document_page_source_changed',
            'expected_content_hash': expected, 'content_sha256': hashed, 'complete': False,
            'summary': '文档正文已变化；不能把不同快照的分页合并。保留旧修订，从 offset=0 重新读取新快照。'}
    if offset > len(text):
        return {'ok': False, 'status': 422, 'reason_code': 'document_page_offset_invalid',
                'total_chars': len(text), 'complete': False, 'summary': 'offset 超过正文长度。'}
    end = min(offset + limit, len(text))
    page = {'content': text[offset:end], 'content_format': fmt, 'content_sha256': hashed,
        'offset': offset, 'next_offset': end, 'max_chars': limit, 'total_chars': len(text),
        'returned_chars': end - offset, 'truncated': end < len(text), 'has_more': end < len(text),
        'complete': end == len(text), 'source_complete': True}
    return {'ok': True, 'source': 'cli', 'data': page,
            'summary': f'正文字符 {offset}:{end}/{len(text)}；后续页需传 expected-content-hash。'}
