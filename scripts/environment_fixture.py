"""Synthetic authenticated binding, allowed only inside an explicit temporary home."""
import os
from pathlib import Path
import tempfile


def authenticate(owner):
    from mino_scout.config import config_dir, save_config, load_config
    root = Path(os.environ.get('MINO_SCOUT_DEV_HOME') or '').resolve()
    if not os.environ.get('MINO_SCOUT_DEV_HOME') or not root.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise ValueError('fixture_requires_temporary_scout_home')
    if config_dir() != root:
        raise ValueError('fixture_scout_home_mismatch')
    cfg = load_config()
    cfg.update(nexus_url='http://127.0.0.1:50101', authenticated_nexus_origin='http://127.0.0.1:50101',
               authenticated_owner_user_id=owner)
    save_config(cfg)
