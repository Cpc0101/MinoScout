"""Offline page-asset contract checks; synthetic hierarchy is not device acceptance."""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.page_assets import capture, derive, use
from mino_scout.runtime.script_exec import ActionResult, ScriptAbort


def run():
    nodes = [{'resource_id': 'com.fixture:id/submit', 'text': 'Submit', 'visible': True},
             {'resource_id': 'com.fixture:id/name', 'text': 'Name', 'visible': True, 'editable': True},
             {'text': 'secret', 'sensitive': True, 'visible': True}]
    page = derive(nodes, 'android')
    assert len(page['controls']) == 2 and 'secret' not in json.dumps(page)
    for platform in ('mac', 'win'):
        assert all(row['locator_spec']['ax' if platform == 'mac' else 'uia']['selector']['kind'] == 'text' for row in derive(nodes, platform)['controls'])
    with tempfile.TemporaryDirectory(prefix='mino-page-assets-') as temporary:
        case = SimpleNamespace(_model_gate=SimpleNamespace(run_purpose='authoring'), _debug=False, env='test', _tested_build='build1',
                               output_dir=Path(temporary), run_id='task1', session_id='session1', _result_observations={}, _guard=lambda: None)
        observed = ActionResult(ok=True, status='pass', summary='Synthetic contract tree', data={'nodes': nodes, 'truncated': False})
        app = SimpleNamespace(_case=case, key='APP', _platform='android', _package='com.fixture', _pages={}, _page_key='before',
                              hierarchy=lambda: observed, on_page=lambda key: setattr(app, '_page_key', key))
        case._result_observations[id(observed)] = {'result': observed, 'app': 'APP', 'observation_id': 'obs1'}
        app.observe = lambda *args, **kw: ActionResult(ok=True, status='pass', summary='Synthetic unique lookup', data={'known': True, 'value': 1})
        paths, publications = {}, []
        def publish(path, *, asset_id, version, **options):
            paths[asset_id] = path; publications.append(asset_id)
            return {'asset_id': asset_id, 'version': version, 'role': 'generated'}
        assets = SimpleNamespace(case=case, publish=publish, fetch=lambda asset_id, **kw: paths[asset_id])
        first = capture(assets, app, 'home')
        assert capture(assets, app, 'home')['asset_id'] == first['asset_id']
        assert len(list((Path(temporary) / 'pages').glob('*.json'))) == 1
        assert use(assets, app, first['asset_id']) == 'home'
        before = app._pages['home']; app._page_key = 'before'
        app.observe = lambda *args, **kw: ActionResult(ok=True, status='pass', summary='Synthetic ambiguous lookup', data={'known': True, 'value': 2})
        try: capture(assets, app, 'home')
        except ScriptAbort as exc: assert exc.reason_code == 'page_asset_locator_unverified'
        else: raise AssertionError('ambiguous selector was published')
        assert app._pages['home'] is before and app._page_key == 'before' and len(publications) == 2
        try: use(assets, app, first['asset_id'])
        except ScriptAbort as exc: assert exc.reason_code == 'page_asset_locator_unverified'
        else: raise AssertionError('stale selector reused')
        assert app._pages['home'] is before and app._page_key == 'before'
        case._tested_build = 'build2'
        try: use(assets, app, first['asset_id'])
        except ScriptAbort as exc: assert exc.reason_code == 'page_asset_build_mismatch'
        else: raise AssertionError('wrong build asset reused')
        print(json.dumps({'ok': True, 'checks': ['unique_native_selectors', 'secret_exclusion', 'no_coordinates', 'idempotent_capture',
                    'selector_readback', 'failed_capture_rollback', 'failed_reuse_rollback', 'build_scope']}))


if __name__ == '__main__':
    run()
