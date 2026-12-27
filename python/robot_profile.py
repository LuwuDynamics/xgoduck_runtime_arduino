"""Persistent robot appearance / model-set profile (XGO-Duck vs XGO-BD)."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from app_paths import DATA

PYTHON_DIR = Path(__file__).resolve().parent
PROFILE_PATH = DATA / 'robot_profile.json'
DEFAULT_PROFILE = 'duck'

PROFILES = {
    'duck': {
        'id': 'duck',
        'name': 'XGO-Duck',
        'appearance': 'XGO-Duck',
        'model_subdir': '',
        'default_camera_flip': False,
    },
    'bd': {
        'id': 'bd',
        'name': 'XGO-BD',
        'appearance': 'XGO-BD',
        'model_subdir': 'bd_models',
        'default_camera_flip': True,
    },
}


def validate_robot_profile(profile) -> str:
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError('unknown robot profile; expected duck or bd')
    return profile


def profile_model_dir(profile: str) -> Path:
    pid = validate_robot_profile(profile)
    subdir = PROFILES[pid]['model_subdir']
    return PYTHON_DIR / subdir if subdir else PYTHON_DIR


def profile_info(profile: str) -> dict:
    pid = validate_robot_profile(profile)
    meta = PROFILES[pid]
    return {
        'id': meta['id'],
        'name': meta['name'],
        'appearance': meta['appearance'],
        'model_dir': meta['model_subdir'] or '.',
        'default_camera_flip': meta['default_camera_flip'],
    }


def load_robot_profile(path: Path = PROFILE_PATH) -> str:
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return validate_robot_profile(raw.get('profile'))
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_PROFILE


def save_robot_profile(profile: str, path: Path = PROFILE_PATH) -> str:
    pid = validate_robot_profile(profile)
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=dest.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(json.dumps({'profile': pid}, indent=2) + '\n')
    try:
        os.chmod(tmp, 0o644)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return pid
