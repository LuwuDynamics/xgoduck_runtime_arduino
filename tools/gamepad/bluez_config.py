#!/usr/bin/env python3
"""Idempotent BlueZ & kernel Bluetooth settings for broad gamepad compatibility."""
import os
from pathlib import Path
import re
import secrets
import subprocess

BLUEZ_MAIN_CONF = Path('/etc/bluetooth/main.conf')
BLUEZ_STATE_DIR = Path('/var/lib/bluetooth')
MODPROBE_BT_CONF = Path('/etc/modprobe.d/duck-bluetooth.conf')
ERTM_PARAM = Path('/sys/module/bluetooth/parameters/disable_ertm')
MAC_RE = re.compile(r'^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$')

GENERAL_SETTINGS = (
    ('Privacy', 'device'),
    ('FastConnectable', 'true'),
    ('JustWorksRepairing', 'confirm'),
)
MODPROBE_CONTENT = '# Improve classic Bluetooth gamepad compatibility (e.g. Xbox One S).\noptions bluetooth disable_ertm=1\n'


def update_main_conf_text(text, settings=GENERAL_SETTINGS):
    desired = dict(settings)
    lines = text.splitlines()
    out = []
    section = None
    seen_general = False
    written = set()

    def flush_missing():
        for key, value in settings:
            if key not in written:
                out.append(f'{key} = {value}')
                written.add(key)

    for line in lines:
        stripped = line.strip()
        sec_match = re.fullmatch(r'\[([^\]]+)\]', stripped)
        if sec_match:
            if section == 'General':
                flush_missing()
            section = sec_match.group(1).strip()
            if section == 'General':
                seen_general = True
            out.append(line)
            continue
        if section == 'General':
            m = re.match(r'^\s*#?\s*([A-Za-z0-9_]+)\s*=', line)
            if m and m.group(1) in desired:
                key = m.group(1)
                if key not in written:
                    out.append(f'{key} = {desired[key]}')
                    written.add(key)
                elif not stripped.startswith('#'):
                    # Drop duplicate uncommented definitions of the same key.
                    continue
                else:
                    out.append(line)
                continue
        out.append(line)

    if section == 'General':
        flush_missing()
    elif not seen_general:
        prefix = ['[General]'] + [f'{key} = {value}' for key, value in settings]
        out = prefix + ([''] + out if out else [])

    result = '\n'.join(out) + '\n'
    return result, result != text


def ensure_adapter_irks(state_dir=BLUEZ_STATE_DIR):
    """Ensure every BlueZ adapter dir has an identity IRK file.

    UNO Q's kernel disables CONFIG_CRYPTO_USER_API_SKCIPHER/HASH (AF_ALG),
    so BlueZ 5.82's generate_and_write_irk() fails with 'Failed to open crypto'
    and leaves Privacy disabled unless /var/lib/bluetooth/<MAC>/identity exists.
    """
    state_dir = Path(state_dir)
    created = []
    if not state_dir.is_dir():
        return created
    for entry in sorted(state_dir.iterdir()):
        if not entry.is_dir() or not MAC_RE.fullmatch(entry.name):
            continue
        identity = entry / 'identity'
        if identity.is_file():
            text = identity.read_text(encoding='utf-8', errors='replace')
            if re.search(r'(?m)^IdentityResolvingKey=[0-9A-Fa-f]{32}\s*$', text):
                continue
        key = secrets.token_hex(16).upper()
        tmp = identity.with_suffix('.tmp')
        tmp.write_text(f'[General]\nIdentityResolvingKey={key}\n', encoding='utf-8')
        os.chmod(tmp, 0o600)
        tmp.replace(identity)
        created.append(entry.name)
    return created


def apply_bluez_config(main_conf=BLUEZ_MAIN_CONF, modprobe_conf=MODPROBE_BT_CONF,
                       ertm_param=ERTM_PARAM, state_dir=BLUEZ_STATE_DIR, *, restart_service=True):
    main_conf = Path(main_conf)
    modprobe_conf = Path(modprobe_conf)
    ertm_param = Path(ertm_param)

    existing = main_conf.read_text(encoding='utf-8') if main_conf.is_file() else ''
    updated, main_changed = update_main_conf_text(existing)
    if main_changed:
        main_conf.parent.mkdir(parents=True, exist_ok=True)
        tmp = main_conf.with_suffix('.conf.tmp')
        tmp.write_text(updated, encoding='utf-8')
        tmp.replace(main_conf)

    irks_created = ensure_adapter_irks(state_dir)

    modprobe_changed = False
    existing_modprobe = modprobe_conf.read_text(encoding='utf-8') if modprobe_conf.is_file() else ''
    if existing_modprobe != MODPROBE_CONTENT:
        modprobe_conf.parent.mkdir(parents=True, exist_ok=True)
        tmp = modprobe_conf.with_suffix('.conf.tmp')
        tmp.write_text(MODPROBE_CONTENT, encoding='utf-8')
        tmp.replace(modprobe_conf)
        modprobe_changed = True

    if ertm_param.exists():
        try:
            if ertm_param.read_text(encoding='utf-8').strip() not in ('Y', '1'):
                ertm_param.write_text('1\n', encoding='utf-8')
        except OSError:
            pass

    if (main_changed or irks_created) and restart_service:
        subprocess.run(['systemctl', 'restart', 'bluetooth.service'], check=False)

    return {'main_conf_changed': main_changed, 'irks_created': irks_created, 'modprobe_changed': modprobe_changed}


if __name__ == '__main__':
    print(apply_bluez_config())
