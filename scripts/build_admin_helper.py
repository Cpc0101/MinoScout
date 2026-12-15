#!/usr/bin/env python3
"""Build a stable external helper from a verified fixed runtime and frozen source commit."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mino_scout.tools.update.fixed_update import unpack


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--manifest', type=Path, required=True)
    ap.add_argument('--base-archive', type=Path, required=True)
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).strip():
        raise RuntimeError('helper source must be a clean frozen commit')
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    manifest = json.loads(args.manifest.read_text())
    item = next(item for item in manifest['items'] if (item['os'], item['arch']) == ('darwin', 'arm64'))
    if digest(args.base_archive) != item['sha256'] or args.base_archive.stat().st_size != item['bytes']:
        raise ValueError('base release archive digest/size mismatch')
    with tempfile.TemporaryDirectory(prefix='mino-admin-helper-build-') as directory:
        folder = Path(directory)
        layers = unpack(args.base_archive, folder / 'payload')
        helper = folder / 'admin-helper'
        shutil.copytree(layers / 'runtime', helper, symlinks=True)
        shutil.copytree(layers / 'app', helper / 'app', symlinks=True)
        shutil.copy2(layers / 'layers.txt', helper / 'layers.txt')
        overlays = ['mino_scout/cli.py', 'mino_scout/tools/update/admin_maintenance.py']
        hashes = {}
        for name in overlays:
            shutil.copy2(ROOT / name, helper / 'app' / name)
            hashes[name] = digest(ROOT / name)
        provenance = {'kind': 'isolated-administrator-helper', 'source_commit': commit,
            'base_build_id': manifest['build_id'], 'base_manifest_sha256': digest(args.manifest),
            'base_archive_sha256': digest(args.base_archive), 'overlays_sha256': hashes,
            'not_a_new_scout_release': True}
        (helper / 'ADMIN_HELPER_PROVENANCE.json').write_text(json.dumps(provenance, indent=2))
        (helper / 'app/mino_scout/BUILD.json').write_text(json.dumps({
            'build_id': 'admin-helper-' + commit[:12], 'source_commit': commit, 'dirty': False,
            'identity_kind': 'administrator-helper'}))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(args.output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for path in sorted(helper.rglob('*')):
                if path.is_symlink():
                    raise ValueError('helper payload contains a symlink')
                if path.is_file():
                    archive.write(path, path.relative_to(folder))
        provenance.update(artifact_sha256=digest(args.output), artifact_bytes=args.output.stat().st_size)
        args.output.with_suffix('.provenance.json').write_text(json.dumps(provenance, indent=2))
        print(json.dumps(provenance))


if __name__ == '__main__':
    main()
