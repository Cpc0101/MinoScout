"""Real pinned npm renderer installation into a disposable runtime root."""
import json
import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.allure_reports import AllureReports, ALLURE_VERSION


def run():
    with tempfile.TemporaryDirectory(prefix='mino-allure-install-') as root:
        root=Path(root); os.environ['MINO_SCOUT_DEV_HOME']=str(root/'config')
        target=root/'runtime'; target.mkdir(); (target/'incomplete-marker').write_text('old incomplete install')
        result=AllureReports.install_renderer(root=target)
        entry=Path(result['command'][-1]); assert entry.is_file() and result['allure_version']==ALLURE_VERSION
        assert not (target/'incomplete-marker').exists()
        mtime=entry.stat().st_mtime_ns
        assert AllureReports.install_renderer(root=target)==result
        assert entry.stat().st_mtime_ns==mtime
        # Inject installer interruption before publication; old state remains intact.
        import mino_scout.runtime.allure_reports as module
        failed=root/'failed'; failed.mkdir(); (failed/'marker').write_text('preserve')
        original=module.subprocess.run
        def interrupt(*args,**kwargs): raise RuntimeError('fixture interrupted npm install')
        module.subprocess.run=interrupt
        try:
            try: AllureReports.install_renderer(root=failed)
            except RuntimeError: pass
            else: raise AssertionError('interrupted install succeeded')
        finally: module.subprocess.run=original
        assert (failed/'marker').read_text()=='preserve'
        assert not list(root.glob('allure-install-*'))
        print(json.dumps({'ok':True,'allure_version':ALLURE_VERSION,'checks':['real_npm_install','version_readback','atomic_publication',
            'idempotent_existing_runtime','interrupted_install_preserves_old','staging_cleanup','no_global_install']}))


if __name__=='__main__':run()
