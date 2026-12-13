"""Page assets are derived from Scout observations, not hand-entered UI positions."""
from __future__ import annotations
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from mino_scout.runtime.records import scrub

_CELLS = {'android': 'uiautomator', 'ios': 'xcuitest', 'web': 'playwright', 'mac': 'ax', 'win': 'uia'}


def _reject(message, reason='page_asset_invalid'):
    from mino_scout.runtime.script_contract import ScriptAbort
    raise ScriptAbort(message, reason_code=reason, status='blocked')


def _asset_nodes(nodes):
    if not isinstance(nodes, list) or len(nodes) > 5000:
        _reject('页面节点超过资产预算', 'page_asset_observation_invalid')
    out = []
    for node in nodes:
        if not isinstance(node, dict):
            _reject('页面节点不是对象', 'page_asset_observation_invalid')
        if node.get('sensitive') or node.get('secret_value') or node.get('visible') is False:
            continue
        row = {}
        for key in ('resource_id', 'content_desc', 'text', 'role'):
            if key not in node:
                continue
            value = node[key]
            if not isinstance(value, str) or len(value) > 2048:
                _reject('页面字段类型或长度无效', 'page_asset_observation_invalid')
            row[key] = value
        for key in ('visible', 'editable'):
            if key in node:
                if type(node[key]) is not bool:
                    _reject('页面状态字段类型无效', 'page_asset_observation_invalid')
                row[key] = node[key]
        if row.get('editable'):
            row.pop('text', None)
        out.append(row)
    return out


def derive(nodes, platform):
    if platform not in _CELLS or not isinstance(nodes, list) or not nodes:
        _reject('页面结构不可用，Agent 必须取得新的 Scout 观察', 'page_asset_observation_required')
    nodes = _asset_nodes(nodes)
    roles_allowed = {'button', 'link', 'textbox', 'combobox', 'checkbox', 'radio', 'switch', 'heading',
                     'tab', 'menuitem', 'option', 'alert', 'status', 'img', 'treeitem', 'listitem', 'dialog',
                     'cell', 'row', 'columnheader', 'rowheader', 'table', 'list', 'group', 'navigation',
                     'main', 'region', 'progressbar', 'slider', 'spinbutton', 'searchbox'}
    counts = Counter((key, row.get(key)) for row in nodes for key in ('resource_id', 'content_desc', 'text') if row.get(key))
    roles = Counter((row.get('role'), row.get('content_desc') or row.get('text')) for row in nodes if row.get('role') in roles_allowed and (row.get('content_desc') or row.get('text')))
    controls, anchors = [], []
    for row in nodes:
        selector = None
        if platform == 'web':
            name = row.get('content_desc') or ('' if row.get('editable') else row.get('text'))
            if row.get('role') in roles_allowed and name and roles[(row['role'], name)] == 1:
                selector = {'kind': 'role', 'value': row['role'], 'name': name, 'exact': True}
        else:
            keys = ('resource_id', 'content_desc', 'text') if platform == 'android' else ('content_desc', 'text') if platform == 'ios' else ('text',)
            for key in keys:
                if row.get(key) and counts[(key, row[key])] == 1:
                    kind = key if platform in {'android', 'ios'} else 'text'
                    selector = {'kind': kind, 'value': row[key]}
                    break
        if selector is None:
            continue
        control_id = 'control_' + hashlib.sha256(json.dumps(selector, sort_keys=True).encode()).hexdigest()[:16]
        label = row.get('text') or row.get('content_desc') or row.get('resource_id') or control_id
        controls.append({'id': control_id, 'label': label, 'locator_spec': {_CELLS[platform]: {'selector': selector, 'require_unique': True}}})
        if row.get('text') and counts[('text', row['text'])] == 1 and not row.get('editable'):
            anchors.append(row['text'])
    if not controls or not anchors:
        _reject('当前结构没有唯一定位或页面锚点，Agent 应继续探索；不生成坐标降级资产', 'page_asset_insufficient_structure')
    if len(controls) > 200:
        _reject('页面控件超过单次资产预算，Agent 应拆分页面状态后重新观察', 'page_asset_control_limit')
    return {'controls': controls, 'states': [{'anchors': anchors[:3]}]}


def capture(assets, app, page_key):
    if assets.case is not app._case or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(page_key)):
        _reject('页面资产必须绑定当前应用和明确页面编号')
    case = assets.case
    case._guard()
    if case._model_gate.run_purpose != 'authoring' and not case._debug:
        _reject('页面探索资产只在 Agent 编写准备阶段生成', 'page_asset_authoring_required')
    observation = app.hierarchy()
    if not observation.ok or observation.data.get('truncated'):
        _reject('页面观察不完整，不能生成可复用定位', 'page_asset_observation_incomplete')
    record = case._result_observations.get(id(observation))
    if not record or record['result'] is not observation or record['app'] != app.key:
        _reject('页面资产缺本次真实应用观察', 'page_asset_observation_required')
    nodes = observation.data.get('nodes') or []
    page = derive(nodes, app._platform)
    before, previous_key = app._pages.get(page_key), app._page_key
    app._pages[page_key] = page
    try:
        app.on_page(page_key)
        # Read each generated selector through the same Scout channel used by a test.
        for control in page['controls']:
            signal = app.observe(page_key + '.' + control['id'], field='count')
            if not signal.data.get('known') or signal.data.get('value') != 1:
                _reject('生成定位未通过唯一性回读，Agent 应继续探索', 'page_asset_locator_unverified')
        asset = scrub({'contract': 'page_asset.v1', 'page_key': page_key, 'app_key': app.key, 'platform': app._platform,
                      'environment': case.env, 'package': app._package, 'tested_build': case._tested_build,
                      'observation_id': record['observation_id'], 'source_task': case.run_id,
                      'source_session': case.session_id, 'page': page, 'nodes': _asset_nodes(nodes)})
        raw = json.dumps(asset, ensure_ascii=False, sort_keys=True).encode()
        digest = hashlib.sha256(raw).hexdigest()
        output = Path(case.output_dir) / 'pages' / (page_key + '-' + digest[:16] + '.json')
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if output.exists():
            if output.is_symlink() or output.read_bytes() != raw:
                _reject('已有页面资产内容不一致', 'page_asset_integrity_failed')
        else:
            with output.open('xb') as file:
                file.write(raw)
        reference = assets.publish(output, asset_id='page_' + digest, version=1, kind='page_snapshot',
                                   attributes={'app_key': app.key, 'page_key': page_key, 'platform': app._platform,
                                               'environment': case.env, 'tested_build': case._tested_build})
        return {**reference, 'page_key': page_key, 'controls': [{'id': row['id'], 'label': row['label']} for row in page['controls']]}
    except BaseException:
        if before is None:
            app._pages.pop(page_key, None)
        else:
            app._pages[page_key] = before
        app._page_key = previous_key
        raise


def use(assets, app, asset_id, version=1):
    if assets.case is not app._case:
        _reject('不能跨执行上下文使用页面资产')
    path = assets.fetch(asset_id, version=version, kind='page_snapshot',
                        attributes={'app_key': app.key, 'platform': app._platform, 'environment': assets.case.env})
    asset = json.loads(Path(path).read_text(encoding='utf-8'))
    expected = {'contract': 'page_asset.v1', 'app_key': app.key, 'platform': app._platform,
                'environment': assets.case.env, 'package': app._package}
    if any(asset.get(key) != value for key, value in expected.items()):
        _reject('页面资产与本次目标不匹配', 'page_asset_scope_mismatch')
    if asset.get('tested_build') and asset['tested_build'] != assets.case._tested_build:
        _reject('页面资产构建已过期，Agent 应重新观察生成', 'page_asset_build_mismatch')
    key = asset['page_key']
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(key)) or not isinstance(asset.get('page'), dict):
        _reject('页面资产结构无效')
    before, previous_key = app._pages.get(key), app._page_key
    app._pages[key] = asset['page']
    try:
        app.on_page(key)
        for control in asset['page'].get('controls', []):
            signal = app.observe(key + '.' + control['id'], field='count')
            if not signal.data.get('known') or signal.data.get('value') != 1:
                _reject('复用定位已失效，Agent 应重新探索生成', 'page_asset_locator_unverified')
    except BaseException:
        if before is None:
            app._pages.pop(key, None)
        else:
            app._pages[key] = before
        app._page_key = previous_key
        raise
    return key
