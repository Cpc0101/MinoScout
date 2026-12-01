#!/usr/bin/env python3
"""Temporary repository checks for explicit environment selection, without devices."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.reuse_plan import build_plan


def main():
    with tempfile.TemporaryDirectory(prefix='mino-env-reuse-') as folder:
        root=Path(folder)
        (root/'config.yaml').write_text('apps:\n  shop:\n    platform: web\n    url: https://fixture.invalid\n    fixtures:\n      common: ready\n    envs:\n      pre: {}\n')
        req=root/'tests'/'REQ'; req.mkdir(parents=True)
        for cid,fixture in [('A','common'),('B','test_only')]:
            source={'kind':'feishu_sheet','url':'https://fixture.feishu.cn/sheets/source','sheet_id':'fixture','range':'A1:G3','case_id':cid,'requirement_id':'REQ','content_sha256':'a'*64,'columns':{'case_id':'A','preconditions':'E','steps':'F','expectations':'G'}}
            (req/(cid+'.py')).write_text('CASE_SOURCE = '+repr(source)+'\ndef run(case):\n    app = case.init(case.config.shop)\n    print(app.fixture('+repr(fixture)+'))\n')
        receipt={'read_id':'fixture-read','content_hash':'b'*64,'units':['A','B'],'requirement_id':'REQ','sheet_id':'fixture'}
        full=build_plan(root,'pre',requirement='REQ',scope='full',source_receipt=receipt)
        assert not full['ok'] and 'fixture_missing' in {b['code'] for b in full['blockers']}
        limited=build_plan(root,'pre',requirement='REQ',scope='environment',selected=['A'],source_receipt=receipt)
        assert limited['ok'],limited['blockers']
        assert list(limited['cases'])==['A'] and limited['source']['expected_units']==['A','B']
        assert limited['scope']=='environment' and limited['selected']==['A']
        missing=build_plan(root,'pre',requirement='REQ',scope='environment',selected=[],source_receipt=receipt)
        assert not missing['ok'] and 'source_selection_required' in {b['code'] for b in missing['blockers']}
        outside=build_plan(root,'pre',requirement='REQ',scope='environment',selected=['C'],source_receipt=receipt)
        assert not outside['ok'] and 'source_selection_outside_source' in {b['code'] for b in outside['blockers']}
        file=root/'receipt.json';file.write_text(json.dumps(receipt))
        result=subprocess.run([sys.executable,'-m','mino_scout.cli','reuse-plan',str(root),'--env','pre','--requirement','REQ','--scope','environment','--select','A','--source-receipt',str(file),'--json'],text=True,capture_output=True)
        assert result.returncode==0,result.stderr+result.stdout
        payload=json.loads(result.stdout);assert payload['ok'] and payload['selected']==['A']
        def git(*args):
            return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
        git('init', '-q')
        (root / '.gitignore').write_text('tests/REQ/local.py\n')
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
        (req / 'local.py').write_text((req / 'A.py').read_text())
        pinned = subprocess.run([*result.args, '--pin-revision'], text=True, capture_output=True)
        assert pinned.returncode == 0 and json.loads(pinned.stdout)['script_revision'] == git('rev-parse', 'HEAD'), pinned
        batch_args = ['batch' if arg == 'environment' else arg for arg in result.args]
        unpinned = subprocess.run(batch_args, text=True, capture_output=True)
        assert unpinned.returncode == 2 and 'reuse_plan_batch_requires_pinned_revision' in unpinned.stderr, unpinned
        batch = subprocess.run([*batch_args, '--pin-revision'], text=True, capture_output=True)
        assert batch.returncode == 0, batch.stderr + batch.stdout
        batch_plan = json.loads(batch.stdout)
        assert batch_plan['scope'] == 'batch' and batch_plan['script_revision'] == git('rev-parse', 'HEAD')
        assert list(batch_plan['cases']) == ['A'] and batch_plan['source']['expected_units'] == ['A', 'B']
        (req / 'A.py').write_text('changed')
        dirty = subprocess.run([*result.args, '--pin-revision'], text=True, capture_output=True)
        assert dirty.returncode == 2 and 'reuse_plan_requires_clean_git_root' in dirty.stderr, dirty
        print('PASS: environment-reuse CLI and fixed SHA; dirty workspace rejected; no target execution')

if __name__=='__main__':
    main()
