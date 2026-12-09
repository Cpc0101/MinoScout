"""Exercise fixed 196->197 full native trees and restore in disposable homes only."""
import argparse,hashlib,json,os,shutil,subprocess,sys,tempfile
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'scripts'))
from mino_scout.tools.update import admin_maintenance as admin,fixed_update as fixed
import check_admin_maintenance as fixture
OLD='0.1.196-c45bcaf3ea0b';NEW='0.1.197-6b5f4867db4b'
fixture.OLD,fixture.NEW=OLD,NEW
class Runtime(fixture.Runtime):
    def start(self):
        exe=self.home/'bin/mino-scout'
        env={**os.environ,'MINO_SCOUT_HOME':str(self.home),'MINO_SCOUT_DEV_HOME':str(self.home)}
        identity=json.loads(subprocess.check_output([str(exe),'identity'],env=env,text=True,timeout=30))
        expected=json.loads((self.home/'bin/app/mino_scout/BUILD.json').read_text())
        assert identity['process_build']['build_id']==expected['build_id'],identity
        assert identity['process_build']['source_commit']==expected['source_commit']
        print('NATIVE_IDENTITY',expected['build_id'],flush=True)
        return super().start()
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--old-manifest',type=Path,required=True);ap.add_argument('--old-archive',type=Path,required=True);ap.add_argument('--manifest',type=Path,required=True);ap.add_argument('--archive',type=Path,required=True);args=ap.parse_args()
    manifest=json.loads(args.manifest.read_text());oldmanifest=json.loads(args.old_manifest.read_text())
    for m,p in [(manifest,args.archive),(oldmanifest,args.old_archive)]:
        item=next(i for i in m['items'] if i['os']=='darwin' and i['arch']=='arm64')
        assert p.stat().st_size==item['bytes'] and hashlib.sha256(p.read_bytes()).hexdigest()==item['sha256']
    assert manifest['build_id']==NEW and oldmanifest['build_id']==OLD
    for fail in (False,True):
        with tempfile.TemporaryDirectory(prefix='sr035-fulltree-native-') as tmp:
            home=Path(tmp);payload=fixed.unpack(args.old_archive,home/'old-payload')
            shutil.copytree(payload/'runtime',home/'bin',symlinks=True);shutil.copytree(payload/'app',home/'bin/app')
            shutil.copy2(payload/'layers.txt',home/'bin/layers.txt')
            with (home/'bin/layers.txt').open('a') as out:out.write('browser bw-a62118a0c0\n')
            (home/'bin/ms-playwright').mkdir();(home/'bin/ms-playwright/keep-browser').write_bytes(b'preserved browser fixture')
            (home/'config.json').write_text(json.dumps({'scout_id':'fixture-node','nexus_url':'https://fixture.invalid','token':'fixture-only'}))
            (home/'accounts').mkdir();(home/'accounts/unsynced.json').write_bytes(b'{"pending":true,"unknown":true}')
            (home/'updates').mkdir();(home/'updates/original.json').write_bytes(b'{"state":"expired","not_attempted":true}')
            protected={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in [home/'config.json',home/'accounts/unsynced.json',home/'updates/original.json',home/'bin/ms-playwright/keep-browser']}
            runtime=Runtime(home,fail=fail)
            try:
                with patch.dict(os.environ,{'MINO_SCOUT_HOME':str(home),'MINO_SCOUT_DEV_HOME':str(home)}):
                    params=dict(maintenance_id='fulltree-197-fixture',original_operation_id='original-expired-197',node_id='fixture-node',old_build=OLD,target_build=NEW,release_tag='v0.1.197',manifest=manifest,archive=args.archive,allow_interrupt=True,runtime=runtime,timeout=3)
                    result=admin.replace(home,**params)
                    assert result['state']==('restored' if fail else 'succeeded'),result
                    assert runtime.loaded['build_id']==(OLD if fail else NEW)
                    assert all(hashlib.sha256(p.read_bytes()).hexdigest()==h for p,h in protected.items())
                    starts=runtime.starts;assert admin.replace(home,**params)==result and runtime.starts==starts
                    assert result['original_history_modified'] is False and result['automatic_rollback_declared'] is False
                    previous=home/'admin-maintenance/fulltree-197-fixture/verified-backup-bin'
                    fixed._checked_install(previous,OLD,oldmanifest['source_commit'])
                    assert admin._tree_digest(previous)==result['old_tree_sha256']
                    print('PASS full combined native runtime/app replacement; failure=',fail,'state=',result['state'],'config/history/unsynced/browser preserved; repeat no restart',flush=True)
            finally:
                if runtime.process.poll() is None:runtime.stop(runtime.status())
if __name__=='__main__':main()
