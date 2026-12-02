#!/usr/bin/env python3
"""Offline update precedence and no-install gates on a disposable prefix."""
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.tools.update import self_update, app_version
from mino_scout.tools.update.version_order import compare_versions


def main():
    ordered = ['0.1.187-alpha', '0.1.187-alpha.1', '0.1.187-alpha.beta',
               '0.1.187-beta', '0.1.187-beta.2', '0.1.187-beta.11',
               '0.1.187-rc.1', '0.1.187', '0.1.188', '0.1.190', '0.2.0']
    for a, b in zip(ordered, ordered[1:]):
        assert compare_versions(a, b) == -1 and compare_versions(b, a) == 1
    assert compare_versions('v0.1.188+build.1', '0.1.188+build.2') == 0
    for value in ['', 'dev-abcd', '0.1', '0.01.188', '0.1.188-01', '0.1.188+']:
        assert compare_versions(value, '0.1.188') is None
    with tempfile.TemporaryDirectory(prefix='mino-update-order-') as root:
        item = {'version': '0.1.187', 'url': 'https://fixture.invalid/archive',
                'layers': {'app': {'key': '0.1.187', 'url': 'https://fixture.invalid/app'}}}
        plan = {'mode': 'layers', 'bytes': 1024, 'steps': [{'layer': 'app'}]}
        with patch.object(self_update, 'config_dir', return_value=Path(root)), \
             patch.object(self_update, 'fetch_json', return_value={'version': '0.1.187'}), \
             patch.object(self_update, 'pick_manifest_item', return_value=item), \
             patch.object(self_update, 'installed_layers', return_value={'app': '0.1.188'}), \
             patch.object(self_update, 'plan_scout_update', return_value=plan), \
             patch.object(self_update, 'apply_plan_step') as install, \
             patch.object(self_update, 'save_config') as save, \
             patch.object(self_update.UP, 'emit'), \
             patch.object(app_version, 'read_app_semver', return_value='0.1.188') as version:
            ahead = self_update.check_update(manifest_url='https://fixture.invalid/manifest')
            assert ahead['version_relation'] == 'local_ahead' and not ahead['update_available']
            assert ahead['downgrade_available'] and ahead['bytes'] == 0 and ahead['layers'] == []
            assert ahead['requires_confirmation'] is False
            for current, relation, available in [('0.1.186', 'upgrade', True),
                    ('0.1.187', 'same', True), ('dev-abcd', 'unknown', False)]:
                version.return_value = current
                result = self_update.check_update(manifest_url='https://fixture.invalid/manifest')
                assert result['version_relation'] == relation and result['update_available'] == available
                assert result['requires_confirmation'] == available
            for current, reason in [('0.1.188', 'remote_release_older_than_installed'),
                                    ('dev-abcd', 'version_comparison_unknown')]:
                version.return_value = current
                try:
                    self_update.run_update(manifest_url='https://fixture.invalid/manifest', inplace=False)
                except RuntimeError as exc:
                    assert reason in str(exc)
                else:
                    raise AssertionError('unsafe update accepted')
            install.assert_not_called()
            save.assert_not_called()
    print('PASS: numeric/SemVer prerelease/build precedence; downgrade and unknown checks; same-version repair; legacy update rejects before installation/config writes')


if __name__ == '__main__':
    main()
