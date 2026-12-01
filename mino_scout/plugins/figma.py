"""Read-only Figma REST adapter; credentials remain in the Scout secret store."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import re
import tempfile
import time
from urllib.parse import parse_qs, quote, urlsplit

import certifi
import httpx

from mino_scout.plugins.state import secret_value, plugin_dir

API = 'https://api.figma.com/v1'
MAX_BYTES = 8_000_000
MAX_SNAPSHOT_BYTES = 1_500_000
MAX_NODES = 5000
NODE = re.compile(r'^\d+:\d+(?:;[^\s/?#]{1,200})?$')
KEY = re.compile(r'^[A-Za-z0-9_-]{6,128}$')
OPERATIONS = {'check', 'index', 'snapshot', 'images', 'comments', 'versions'}


class FigmaError(ValueError):
    def __init__(self, reason, *, status=422, retry_after=None):
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


def source(url='', file_key='', node_ids=None):
    if node_ids is not None and not isinstance(node_ids, list):
        raise FigmaError('figma_node_ids_invalid')
    ids = list(node_ids or [])
    if url:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except (TypeError, ValueError) as exc:
            raise FigmaError('figma_source_url_invalid') from exc
        parts = parsed.path.strip('/').split('/')
        if (parsed.scheme != 'https' or parsed.hostname not in {'figma.com', 'www.figma.com'}
                or parsed.username or parsed.password or port not in (None, 443)
                or len(parts) < 2 or parts[0] not in {'file', 'design', 'proto'}):
            raise FigmaError('figma_source_url_invalid')
        if file_key and file_key != parts[1]:
            raise FigmaError('figma_file_key_mismatch')
        file_key = parts[1]
        linked = parse_qs(parsed.query).get('node-id', [])
        if linked and not ids:
            ids = [linked[0]]
    if not isinstance(file_key, str) or not KEY.fullmatch(file_key):
        raise FigmaError('figma_file_key_invalid')
    if not isinstance(ids, list) or len(ids) > 20 or any(not isinstance(x, str) for x in ids):
        raise FigmaError('figma_node_ids_invalid')
    ids = list(dict.fromkeys(x.replace('-', ':', 1) if re.fullmatch(r'\d+-\d+', x) else x for x in ids))
    if any(not NODE.fullmatch(x) for x in ids):
        raise FigmaError('figma_node_ids_invalid')
    return file_key, ids


def _get(client, path, params=None):
    with client.stream('GET', API + path, params=params or {}) as response:
        if response.status_code != 200:
            reasons = {401: 'figma_auth_required', 403: 'figma_permission_denied',
                       404: 'figma_resource_missing', 429: 'figma_rate_limited'}
            wait = response.headers.get('retry-after')
            raise FigmaError(reasons.get(response.status_code, 'figma_upstream_failed'),
                             status=response.status_code, retry_after=wait[:100] if wait else None)
        chunks, size = [], 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise FigmaError('figma_response_too_large_select_smaller_nodes')
            chunks.append(chunk)
    try:
        result = json.loads(b''.join(chunks))
    except (ValueError, UnicodeError) as exc:
        raise FigmaError('figma_response_invalid', status=502) from exc
    if not isinstance(result, dict) or result.get('err') or result.get('error'):
        raise FigmaError('figma_response_invalid', status=502)
    return result


def normalize(payload, file_key, roots, version):
    """Flatten selected subtrees without inventing routes, locators or business rules."""
    nodes, interactions, starts = [], [], []
    seen = set()
    stack = [(root, '', '') for root in reversed(roots)]
    while stack:
        raw, parent, frame = stack.pop()
        if not isinstance(raw, dict) or not isinstance(raw.get('id'), str):
            raise FigmaError('figma_node_invalid', status=502)
        nid = raw['id']
        if nid in seen:
            continue
        seen.add(nid)
        if len(seen) > MAX_NODES:
            raise FigmaError('figma_node_limit_select_smaller_nodes')
        children = raw.get('children', [])
        if (not isinstance(children, list) or any(not isinstance(child, dict)
                or not isinstance(child.get('id'), str) for child in children)):
            raise FigmaError('figma_node_invalid', status=502)
        if raw.get('type') in {'FRAME', 'COMPONENT', 'COMPONENT_SET'}:
            frame = nid
        node = {k: deepcopy(raw[k]) for k in ('id', 'name', 'type', 'characters', 'visible',
            'absoluteBoundingBox', 'componentId', 'componentProperties', 'variantProperties',
            'layoutMode', 'layoutSizingHorizontal', 'layoutSizingVertical', 'itemSpacing',
            'paddingLeft', 'paddingRight', 'paddingTop', 'paddingBottom', 'styles', 'fills',
            'strokes', 'strokeWeight', 'cornerRadius', 'constraints', 'description', 'annotations',
            'style', 'effects', 'opacity', 'layoutAlign', 'layoutGrow', 'primaryAxisAlignItems',
            'counterAxisAlignItems', 'minWidth', 'maxWidth', 'minHeight', 'maxHeight') if k in raw}
        node.update(parent_id=parent, frame_id=frame, child_ids=[x['id'] for x in children],
                    source_ref={'file_key': file_key, 'version': version, 'node_id': nid})
        nodes.append(node)
        flow_starts = raw.get('flowStartingPoints') or []
        if not isinstance(flow_starts, list) or any(not isinstance(x, dict) for x in flow_starts):
            raise FigmaError('figma_flow_invalid', status=502)
        for start in flow_starts:
            starts.append({'page_id': nid, 'node_id': start.get('nodeId', ''), 'name': start.get('name', '')})
        explicit = raw.get('interactions') or []
        if not explicit and raw.get('transitionNodeID'):
            explicit = [{'trigger': None, 'actions': [{'type': 'NODE', 'destinationId': raw['transitionNodeID'],
                         'navigation': 'NAVIGATE'}], 'legacy_transition': True}]
        if not isinstance(explicit, list):
            raise FigmaError('figma_interaction_invalid', status=502)
        for index, interaction in enumerate(explicit):
            if not isinstance(interaction, dict):
                raise FigmaError('figma_interaction_invalid', status=502)
            actions = interaction.get('actions') or []
            if not isinstance(actions, list) or any(not isinstance(x, dict) for x in actions):
                raise FigmaError('figma_interaction_invalid', status=502)
            interactions.append({'id': f'{nid}:{index}', 'source_node_id': nid,
                'frame_id': frame, 'trigger': deepcopy(interaction.get('trigger')),
                'actions': deepcopy(actions),
                'legacy_transition': bool(interaction.get('legacy_transition')),
                'evidence': 'design_declared', 'runtime_verified': False,
                'source_ref': {'file_key': file_key, 'version': version, 'node_id': nid}})
        stack.extend((child, nid, frame) for child in reversed(children))
    gaps = []
    if not any(root.get('type') == 'CANVAS' for root in roots):
        gaps.append({'kind': 'page_flow_starts_not_in_selected_subtree'})
    for interaction in interactions:
        pending = list(interaction['actions'])
        while pending:
            action = pending.pop()
            if not isinstance(action, dict):
                raise FigmaError('figma_interaction_invalid', status=502)
            blocks = action.get('conditionalBlocks', [])
            if not isinstance(blocks, list) or any(not isinstance(b, dict) or not isinstance(b.get('actions'), list) for b in blocks):
                raise FigmaError('figma_interaction_invalid', status=502)
            for block in blocks:
                pending.extend(block['actions'])
            destination = action.get('destinationId')
            if destination and destination not in seen:
                gaps.append({'kind': 'destination_outside_snapshot', 'interaction_id': interaction['id'],
                             'node_id': destination})
        if interaction['trigger'] is None:
            gaps.append({'kind': 'interaction_trigger_unknown', 'interaction_id': interaction['id']})
    snapshot = {'schema_version': 1, 'kind': 'figma', 'file_key': file_key, 'version': version,
        'name': payload.get('name', ''), 'last_modified': payload.get('lastModified', ''),
        'scope': {'kind': 'selected_nodes', 'root_ids': [r['id'] for r in roots],
                  'complete': True, 'whole_file': False},
        'nodes': nodes, 'interactions': interactions, 'flow_starting_points': starts, 'gaps': gaps,
        'components': deepcopy(payload.get('components') or {}),
        'business_rules': 'not_inferred', 'test_result': 'not_executed'}
    from mino_scout.runtime.secret_redaction import sanitize
    snapshot = sanitize(snapshot)
    blob = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    if len(blob) > MAX_SNAPSHOT_BYTES:
        raise FigmaError('figma_snapshot_too_large_select_smaller_nodes')
    snapshot['content_hash'] = hashlib.sha256(blob).hexdigest()
    return snapshot


def _cache_path(node_id, identity, file_key, ids, version):
    digest = hashlib.sha256(json.dumps([node_id, identity, file_key, ids, version]).encode()).hexdigest()
    return plugin_dir('mcp', 'figma') / '.source-cache' / (digest + '.json')


def _cached(path):
    try:
        if time.time() - path.stat().st_mtime > 600 or path.stat().st_size > MAX_SNAPSHOT_BYTES + 200:
            return None
        value = json.loads(path.read_text('utf-8'))
        if (not isinstance(value, dict) or value.get('kind') != 'figma'
                or value.get('schema_version') != 1 or not isinstance(value.get('scope'), dict)
                or not isinstance(value['scope'].get('root_ids'), list)
                or any(not isinstance(x, str) for x in value['scope']['root_ids'])
                or any(not isinstance(value.get(k), list) for k in
                       ('nodes', 'interactions', 'flow_starting_points', 'gaps'))):
            return None
        blob = json.dumps({k: v for k, v in value.items() if k != 'content_hash'},
                          sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        return value if hashlib.sha256(blob).hexdigest() == value.get('content_hash') else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _cache_save(path, value):
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = stream.name
            json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))
        os.replace(temporary, path)
        for old in path.parent.glob('*.json'):
            if time.time() - old.stat().st_mtime > 600:
                old.unlink(missing_ok=True)
    except OSError:
        if 'temporary' in locals():
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read(node_id, params, *, client=None, full_snapshot=False, cache_identity=''):
    try:
        operation = params.get('operation', 'index')
        if operation not in OPERATIONS:
            raise FigmaError('figma_read_operation_invalid')
        allowed = {'operation', 'url', 'file_key', 'node_ids', 'version', 'offset', 'limit', 'section', 'cursor'}
        if set(params) - allowed:
            raise FigmaError('figma_read_arguments_invalid')
        offset, limit = params.get('offset', 0), params.get('limit', 20)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
            raise FigmaError('figma_page_invalid')
        version = params.get('version', '')
        if not isinstance(version, str) or (version and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', version)):
            raise FigmaError('figma_version_invalid')
        section = params.get('section', 'nodes')
        if section not in {'nodes', 'interactions', 'flow_starting_points', 'gaps'}:
            raise FigmaError('figma_section_invalid')
        if operation != 'check':
            key, ids = source(params.get('url', ''), params.get('file_key', ''), params.get('node_ids'))
        cursor = params.get('cursor', '')
        if cursor and (operation != 'versions' or not isinstance(cursor, str)
                       or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', cursor)):
            raise FigmaError('figma_version_cursor_invalid')
        if operation == 'snapshot' and not version:
            raise FigmaError('figma_snapshot_version_required_use_index')
        if client is None:
            token = secret_value(node_id, 'mcp', 'figma', 'personal_access_token')
            if not token:
                raise FigmaError('figma_auth_required', status=401)
            with httpx.Client(headers={'X-Figma-Token': token}, verify=certifi.where(),
                              timeout=25, follow_redirects=False) as owned:
                return read(node_id, params, client=owned, full_snapshot=full_snapshot,
                            cache_identity=hashlib.sha256(token.encode()).hexdigest())
        if operation == 'check':
            _get(client, '/me')
            return {'ok': True, 'summary': 'Figma 只读鉴权成功', 'test_result': 'not_executed'}
        query = {'version': version} if version else {}
        if operation in {'index', 'snapshot'}:
            if operation == 'index':
                payload = _get(client, '/files/' + key, {**query, 'depth': 2})
                version = payload.get('version')
                if not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', version):
                    raise FigmaError('figma_version_missing', status=502)
                if query.get('version') and query['version'] != version:
                    raise FigmaError('figma_version_mismatch', status=409)
                document = payload.get('document')
                if not isinstance(document, dict) or not isinstance(document.get('children'), list):
                    raise FigmaError('figma_response_invalid', status=502)
                pages = document['children']
                if any(not isinstance(page, dict) or not isinstance(page.get('id'), str)
                       or not isinstance(page.get('children'), list) for page in pages):
                    raise FigmaError('figma_response_invalid', status=502)
                entries = [{'id': frame['id'], 'name': frame.get('name', ''), 'type': frame.get('type', ''),
                            'page_id': page['id'], 'page_name': page.get('name', '')}
                           for page in pages for frame in page.get('children', [])]
                starts = [{'page_id': page['id'], **start}
                          for page in pages for start in page.get('flowStartingPoints', [])]
                if section not in {'nodes', 'flow_starting_points'}:
                    raise FigmaError('figma_index_section_invalid')
                result = {'file_key': key, 'version': version, 'name': payload.get('name', ''),
                          'section': section, 'section_counts': {'nodes': len(entries), 'flow_starting_points': len(starts)}}
                values = starts if section == 'flow_starting_points' else entries
            else:
                if not ids:
                    raise FigmaError('figma_root_nodes_required_use_index')
                cache = _cache_path(node_id, cache_identity, key, ids, version) if cache_identity else None
                snapshot = _cached(cache) if cache else None
                if snapshot is not None and (snapshot.get('file_key') != key or snapshot.get('version') != version
                        or set(snapshot.get('scope', {}).get('root_ids', [])) != set(ids)):
                    snapshot = None
                cached = snapshot is not None
                if snapshot is None:
                    payload = _get(client, '/files/' + key + '/nodes', {**query, 'ids': ','.join(ids)})
                    actual_version = payload.get('version')
                    if not actual_version or version and actual_version != version:
                        raise FigmaError('figma_version_mismatch', status=409)
                    roots = []
                    for nid in ids:
                        item = (payload.get('nodes') or {}).get(nid)
                        if not isinstance(item, dict) or not item.get('document'):
                            raise FigmaError('figma_node_missing', status=404)
                        roots.append(item['document'])
                        payload.setdefault('components', {}).update(item.get('components') or {})
                    snapshot = normalize(payload, key, roots, actual_version)
                    if cache:
                        _cache_save(cache, snapshot)
                if full_snapshot:
                    return {'ok': True, 'snapshot': snapshot, 'summary': '已读取固定版本的 Figma 设计快照'}
                if params.get('section') == 'snapshot':
                    raise FigmaError('figma_section_invalid')
                values = snapshot[section]
                result = {k: snapshot[k] for k in ('schema_version', 'kind', 'file_key', 'version',
                    'name', 'scope', 'content_hash', 'business_rules', 'test_result')}
                result.update(section=section, section_counts={k: len(snapshot[k]) for k in
                    ('nodes', 'interactions', 'flow_starting_points', 'gaps')})
                result['cache_hit'] = cached
        elif operation == 'images':
            if not ids or not version:
                raise FigmaError('figma_images_require_nodes_and_version')
            payload = _get(client, '/images/' + key, {**query, 'ids': ','.join(ids), 'format': 'png', 'scale': 1})
            if not isinstance(payload.get('images'), dict):
                raise FigmaError('figma_response_invalid', status=502)
            values = [{'node_id': nid, 'url': (payload.get('images') or {}).get(nid),
                       'version': version, 'ephemeral': True} for nid in ids]
            result = {'file_key': key, 'version': version, 'missing_images': [x['node_id'] for x in values if not x['url']]}
        else:
            payload = _get(client, '/files/' + key + '/' + operation,
                           {'page_size': 50, **({'before': cursor} if cursor else {})} if operation == 'versions' else {})
            values = payload.get(operation)
            if not isinstance(values, list) or any(not isinstance(x, dict) for x in values):
                raise FigmaError('figma_response_invalid', status=502)
            pagination = payload.get('pagination', {})
            if (not isinstance(pagination, dict) or (pagination.get('next_page')
                    and not isinstance(pagination['next_page'], str))):
                raise FigmaError('figma_pagination_invalid', status=502)
            result = {'file_key': key, 'version': '', 'revision_pinned': False,
                      'upstream_pagination': pagination, 'upstream_complete': not pagination.get('next_page')}
            if pagination.get('next_page'):
                parsed = urlsplit(pagination['next_page'])
                result['next_cursor'] = parse_qs(parsed.query).get('before', [''])[0]
                if operation == 'versions' and (not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', result['next_cursor'])
                        or result['next_cursor'] == cursor):
                    raise FigmaError('figma_pagination_invalid', status=502)
            if operation == 'comments':
                values = [{k: row[k] for k in ('id', 'message', 'created_at', 'resolved_at', 'parent_id', 'client_meta') if k in row}
                          for row in values]
        selected = values[offset:offset+limit]
        while selected and len(json.dumps(selected, ensure_ascii=False).encode()) > 40_000:
            selected.pop()
        if not selected and offset < len(values):
            raise FigmaError('figma_item_too_large')
        return {'ok': True, 'summary': '已读取 Figma 设计资料；未验证应用', **result,
                'items': selected, 'offset': offset, 'next_offset': offset+len(selected),
                'total': len(values), 'complete': offset+len(selected) >= len(values),
                'all_pages_complete': offset+len(selected) >= len(values) and result.get('upstream_complete', True)}
    except FigmaError as exc:
        return {'ok': False, 'status': exc.status, 'reason_code': str(exc),
                'retryable': exc.status in {429, 502, 503, 504}, 'retry_after': exc.retry_after,
                'summary': str(exc), 'test_result': 'not_executed'}
    except (TypeError, KeyError, AttributeError, ValueError, OverflowError, RecursionError):
        return {'ok': False, 'status': 502, 'reason_code': 'figma_response_invalid',
                'retryable': False, 'summary': 'Figma 返回的数据结构无效', 'test_result': 'not_executed'}
    except httpx.HTTPError:
        return {'ok': False, 'status': 503, 'reason_code': 'figma_transport_failed',
                'retryable': True, 'summary': 'Figma 读取连接失败', 'test_result': 'not_executed'}
