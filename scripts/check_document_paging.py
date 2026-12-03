#!/usr/bin/env python3
"""Offline native-CLI document paging, hash binding and rate-limit smoke."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    from mino_scout.plugins import cli_bridge, feishu_auth
    text = ''.join(f'## Section {i}\n' + '促销😀购买抽奖\\"\n' * 650 for i in range(7))
    raw = json.dumps({'data': {'markdown': text}}, ensure_ascii=False)
    assert 100000 < len(raw.encode()) < 200000
    hashed = hashlib.sha256(text.encode()).hexdigest()
    calls = []
    def entry(*args, **kwargs):
        calls.append((args, kwargs))
        assert kwargs['output_limit'] == 200000
        argv = args[2]
        assert not any(x.startswith(('--offset=', '--max-chars=', '--expected-content-hash=')) for x in argv)
        return {'code': 0, 'stdout': raw, 'stderr': '', 'stdout_truncated': False}
    with tempfile.TemporaryDirectory(prefix='mino-doc-page-') as tmp, \
         patch.object(cli_bridge, 'plugin_dir', return_value=Path(tmp)), \
         patch.object(feishu_auth, 'root', return_value=Path(tmp)), \
         patch.object(feishu_auth, 'ready', return_value=True), \
         patch.object(cli_bridge, 'run_entry', side_effect=entry):
        result, offset = '', 0
        while offset < len(text):
            options = {'doc': 'https://fixture.feishu.cn/docx/Fixture', 'scope': 'section', 'max-chars': 1799}
            if offset:
                options.update(offset=offset, **{'expected-content-hash': hashed})
            params = {'command': ['docs', '+fetch'], 'options': options, 'mode': 'read'}
            command, safe, mode = cli_bridge._arguments(params, 'feishu')
            value = cli_bridge._native('fixture', 'feishu', command, safe)
            assert value['ok'], value
            page = value['data']
            assert len(json.dumps(value, ensure_ascii=False).encode()) < 24000
            assert page['offset'] == offset and page['next_offset'] > offset
            assert page['total_chars'] == len(text) and page['content_sha256'] == hashed
            assert page['truncated'] == (page['next_offset'] < len(text))
            result += page['content']; offset = page['next_offset']
        assert result == text and page['complete'] and page['source_complete']
        before = len(calls)
        denied = cli_bridge._native('fixture', 'feishu', command, {'offset': 1})
        assert denied['reason_code'] == 'document_page_hash_required' and len(calls) == before
        changed = cli_bridge._native('fixture', 'feishu', command, {'offset': 1, 'expected-content-hash': '0'*64})
        assert changed['status'] == 409 and not changed['complete']
        with patch.object(cli_bridge, 'run_entry', return_value={'code': 0, 'stdout_truncated': True}):
            cut = cli_bridge._native('fixture', 'feishu', command, {})
            assert not cut['ok'] and cut['total_chars'] is None and cut['truncated']
        for source in ({'code': 429, 'retry_after': 7}, {'error': {'code': 99991400, 'retry_after_seconds': 3}}):
            with patch.object(cli_bridge, 'run_entry', return_value={'code': 1, 'stdout': json.dumps(source)}):
                rate = cli_bridge._native('fixture', 'feishu', command, {})
                assert rate['status'] == 429 and rate['retry_after'] in (7, 3)
                assert rate['automatic_replay_allowed'] is False
    print(f'PASS: {len(raw.encode())} native bytes; {len(calls)} bounded pages; Unicode reconstruction/hash; changed-source rejection; missing-hash no-dispatch; truncation explicit; 429 delay preserved')
    print('Offline synthetic CLI output only; no credentials, target UI, network or installed Scout changes.')


if __name__ == '__main__':
    main()
