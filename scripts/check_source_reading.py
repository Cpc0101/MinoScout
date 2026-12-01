#!/usr/bin/env python3
"""Isolated source-adapter smoke: real CLI child, simulated Figma HTTPS, no target UI."""
from copy import deepcopy
import json
import hashlib
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    import httpx
    from mino_scout.plugins import figma, cli_bridge, cli_knowledge, host_exec, service, state
    from mino_scout.server_comm import protocol as P
    frame = {'id': '1:1', 'name': 'Team', 'type': 'FRAME', 'children': [
        {'id': '1:2', 'type': 'TEXT', 'name': 'Invite', 'characters': 'Invite member', 'interactions': [
            {'trigger': {'type': 'ON_CLICK'}, 'actions': [{'type': 'NODE', 'navigation': 'NAVIGATE', 'destinationId': '2:1'}]}]}]}
    other = {'id': '2:1', 'type': 'FRAME', 'name': 'Invitation', 'children': []}
    payload = {'name': 'Product', 'version': 'v1', 'lastModified': '2026-12-01T00:00:00Z',
        'document': {'id': '0:0', 'children': [{'id': '0:1', 'type': 'CANVAS', 'children': [frame, other],
                       'flowStartingPoints': [{'nodeId': '1:1', 'name': 'Membership'}]}]},
        'nodes': {'1:1': {'document': frame}, '2:1': {'document': other}}}
    calls = []
    def provider(request):
        assert request.method == 'GET' and request.url.host == 'api.figma.com'
        calls.append(str(request.url))
        if '/images/' in request.url.path: return httpx.Response(200, json={'images': {'1:1': 'https://images.figma.com/fixture.png'}})
        if request.url.params.get('version') == 'wrong': return httpx.Response(200, json={**payload, 'version': 'v2'})
        return httpx.Response(200, json=payload)
    with tempfile.TemporaryDirectory(prefix='mino-sources-') as tmp:
        root = Path(tmp)
        with httpx.Client(transport=httpx.MockTransport(provider)) as client, patch.object(figma, 'plugin_dir', return_value=root):
            index = figma.read('node', {'url': 'https://www.figma.com/design/ABCDEF/Product'}, client=client)
            assert index['complete'] and index['version'] == 'v1' and len(index['items']) == 2
            starts = figma.read('node', {'file_key': 'ABCDEF', 'section': 'flow_starting_points'}, client=client)
            assert starts['items'][0]['nodeId'] == '1:1' and starts['section_counts']['flow_starting_points'] == 1
            args = {'operation': 'snapshot', 'file_key': 'ABCDEF', 'node_ids': ['1:1'], 'version': 'v1', 'limit': 1}
            first = figma.read('node', args, client=client, cache_identity='credential-a')
            second = figma.read('node', {**args, 'offset': first['next_offset']}, client=client, cache_identity='credential-a')
            assert not first['complete'] and second['complete'] and second['cache_hit']
            assert first['content_hash'] == second['content_hash']
            edge = figma.read('node', {**args, 'section': 'interactions'}, client=client, cache_identity='credential-a')['items'][0]
            assert edge['actions'][0]['destinationId'] == '2:1' and edge['runtime_verified'] is False
            gaps = figma.read('node', {**args, 'section': 'gaps', 'limit': 50}, client=client, cache_identity='credential-a')
            assert any(x['kind'] == 'destination_outside_snapshot' for x in gaps['items'])
            total = len(calls)
            figma.read('node', args, client=client, cache_identity='credential-b')
            assert len(calls) == total + 1
            complete = figma.read('node', {**args, 'node_ids': ['1:1', '2:1']}, client=client, full_snapshot=True)['snapshot']
            assert len(complete['nodes']) == 3 and not any(x['kind'] == 'destination_outside_snapshot' for x in complete['gaps']) and not complete['scope']['whole_file']
            for change, reason in (({'version': ''}, 'figma_snapshot_version_required'), ({'version': 'wrong'}, 'figma_version_mismatch'),
                                   ({'node_ids': []}, 'figma_root_nodes_required'), ({'url': 'https://evil.example/design/ABCDEF'}, 'figma_source_url_invalid'),
                                   ({'node_ids': '1:1'}, 'figma_node_ids_invalid'), ({'operation': 'delete'}, 'figma_read_operation_invalid')):
                result = figma.read('node', {**args, **change}, client=client)
                assert not result['ok'] and reason in result['reason_code'], result
            cache = figma._cache_path('node', 'credential-a', 'ABCDEF', ['1:1'], 'v1')
            for broken in ({'scope': []}, {**deepcopy(first), 'content_hash': 'bad'}):
                cache.write_text(json.dumps(broken))
                result = figma.read('node', args, client=client, cache_identity='credential-a')
                assert result['ok'] and not result['cache_hit']
            swapped = deepcopy(complete)
            swapped['file_key'] = 'WRONGKEY'
            swapped['content_hash'] = hashlib.sha256(json.dumps({k:v for k,v in swapped.items() if k != 'content_hash'},
                ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            cache.write_text(json.dumps(swapped))
            assert not figma.read('node', args, client=client, cache_identity='credential-a')['cache_hit']
            image = figma.read('node', {**args, 'operation': 'images'}, client=client)
            assert image['items'][0]['ephemeral']
            assert not figma.read('node', {**args, 'operation': 'images', 'version': ''}, client=client)['ok']
        for status, reason in ((401, 'figma_auth_required'), (403, 'figma_permission_denied'), (429, 'figma_rate_limited')):
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, headers={'retry-after': '3'}))) as client:
                error = figma.read('node', {'operation': 'index', 'file_key': 'ABCDEF'}, client=client)
                assert error['status'] == status and error['reason_code'] == reason
                if status == 429: assert error['retry_after'] == '3' and error['retryable']
        oversized = httpx.MockTransport(lambda req: httpx.Response(200, content=b'x' * (figma.MAX_BYTES+1)))
        with httpx.Client(transport=oversized) as client:
            assert 'too_large' in figma.read('node', {'file_key': 'ABCDEF'}, client=client)['reason_code']
        def versions(request):
            assert request.url.params['page_size'] == '50'
            if request.url.params.get('before'):
                assert request.url.params['before'] == 'v2'
                return httpx.Response(200, json={'versions': [{'id': 'v1'}], 'pagination': {}})
            return httpx.Response(200, json={'versions': [{'id': 'v3'}, {'id': 'v2'}],
                'pagination': {'next_page': 'https://api.figma.com/v1/files/ABCDEF/versions?before=v2'}})
        with httpx.Client(transport=httpx.MockTransport(versions)) as client:
            a = figma.read('node', {'file_key': 'ABCDEF', 'operation': 'versions', 'limit': 1}, client=client)
            assert not a['complete'] and not a['all_pages_complete'] and a['next_cursor'] == 'v2'
            b = figma.read('node', {'file_key': 'ABCDEF', 'operation': 'versions', 'offset': 1}, client=client)
            assert b['complete'] and not b['all_pages_complete']
            c = figma.read('node', {'file_key': 'ABCDEF', 'operation': 'versions', 'cursor': b['next_cursor']}, client=client)
            assert c['all_pages_complete'] and c['items'][0]['id'] == 'v1'
        for operation, malformed in (('index', {'version': 'v1', 'document': []}),
                ('versions', {'versions': [{}], 'pagination': []}),
                ('versions', {'versions': [{}], 'pagination': {'next_page': 'https://api.figma.com/no-cursor'}}),
                ('comments', {'comments': [None]}), ('images', {'images': []})):
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=malformed))) as client:
                bad = figma.read('node', {**args, 'operation': operation}, client=client)
                assert not bad['ok'] and bad['status'] == 502, (operation, bad)
        for patch_node in ({'children': [None]}, {'interactions': [{'actions': [None]}]}, {'flowStartingPoints': ['bad']}):
            malformed = deepcopy(payload)
            malformed['nodes']['1:1']['document'].update(patch_node)
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=malformed))) as client:
                bad = figma.read('node', args, client=client)
                assert not bad['ok'] and bad['status'] == 502, bad
        conditional = deepcopy(frame)
        conditional['children'][0]['interactions'][0]['actions'] = [{'type': 'CONDITIONAL', 'conditionalBlocks':
            [{'actions': [{'type': 'NODE', 'destinationId': '9:9'}]}]}]
        graph = figma.normalize(payload, 'ABCDEF', [conditional], 'v1')
        assert any(x.get('node_id') == '9:9' for x in graph['gaps'])
        entry = root / 'invoke'
        entry.write_text(f'''#!{sys.executable}\nimport sys,json\nfrom pathlib import Path\na=sys.argv[1:]\nif '--version' in a: print('lark-cli 3.5.2');sys.exit(0)\nif '--help' in a:\n print('Usage: --url string --sheet-id string --range string --include string --as string');sys.exit(2 if 'unknown' in a else 0)\nif '--range=A1:Z9999' in a: print('x'*60000);sys.exit(0)\nprint(json.dumps({{'ok':True,'args':a,'rows':[['CASE-'+str(i),'数据'+str(i)] for i in range(650)]}},ensure_ascii=False))\n''')
        entry.chmod(0o700)
        with patch.object(cli_bridge, 'plugin_dir', return_value=root), patch.object(cli_knowledge, 'plugin_dir', return_value=root), \
             patch('mino_scout.plugins.feishu_auth.ready', return_value=True), patch('mino_scout.plugins.feishu_auth.root', return_value=root), \
             patch.object(host_exec, '_plugin_secrets', return_value=[]):
            receipt = cli_bridge.call('node', 'feishu', {'command': ['sheets', '+cells-get'], 'mode': 'read',
                'options': {'url': 'https://tenant.feishu.cn/sheets/ABCDEF', 'range': 'A1:B651', 'as': 'user'}})
            assert receipt['ok'] and len(receipt['data']['rows']) == 650
            assert receipt['data']['args'].count('--as=user') == 1
            assert len(json.dumps(receipt['data'], ensure_ascii=False).encode()) > 8192
            large = cli_bridge.call('node', 'feishu', {'command': ['sheets', '+cells-get'], 'mode': 'read', 'options': {'range': 'A1:Z9999'}})
            assert large['ok'] is False and large['reason_code'] == 'cli_output_truncated'
            capabilities = cli_knowledge.capabilities('node', 'feishu', {'command': ['sheets', '+cells-get']})
            assert capabilities['cli_version'] == 'lark-cli 3.5.2' and 'range' in capabilities['options'] and capabilities['schema_hash']
            assert not cli_knowledge.capabilities('node', 'feishu', {'command': ['unknown']})['command_supported']
            for options in ({'url': 'https://evil.example/sheets/ABCDEF'}, {'url': 'http://tenant.feishu.cn/sheets/ABCDEF'},
                            {'url': 'https://tenant.feishu.cn:8443/sheets/ABCDEF'}, {'as': 'admin'}, {'output-path': '/tmp/private'}, {'params': '@secret'}):
                result = cli_bridge.call('node', 'feishu', {'command': ['sheets', '+cells-get'], 'mode': 'read', 'options': options})
                assert not result['ok'] and result['reason_code'] == 'cli_invalid_arguments'
        class Core:
            node_id = 'node'
            _plugins_ready = True
        with patch.object(figma, 'read', return_value={'ok': False, 'status': 403, 'reason_code': 'figma_permission_denied'}), \
             patch.object(service, 'status_list', return_value=[]):
            ev = service.handle_plugin_cap(Core(), P.Execute(run_id='', step_idx=-1, sn='', capability_id='plugin.mcp.figma', params={'operation': 'index'}), 'plugin.mcp.figma')
            assert ev.raw_response['ok'] is False and ev.raw_response['status'] == 403
        spec = state.spec('mcp', 'figma')
        assert not spec['needs_install'] and spec['fields'][0]['secret']
    print(json.dumps({'ok': True, 'checks': ['pinned design pages/cache/graph/gaps', 'auth/rate-limit/size errors',
        'real CLI subprocess/large JSON/identity/contract', 'argument boundary', 'Scout plugin structured errors'],
        'live_provider_or_target_ui': False}))


if __name__ == '__main__':
    main()
