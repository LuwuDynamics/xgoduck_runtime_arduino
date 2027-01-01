#!/bin/bash
# One-time UNO Q host setup and official default App.
# Detects the startup USB role. App Lab Run starts the App and uploads the sketch.
# SSH / Network Mode control:
#   --enable-ssh  | DUCK_SSH_MODE=enable   (default) Try to enable SSH and mDNS
#   --disable-ssh | DUCK_SSH_MODE=disable  Disable ssh.service + avahi-daemon.service
#   --keep-ssh    | DUCK_SSH_MODE=keep     Leave current host SSH state unchanged
set -euo pipefail
if [ "$(id -u)" != 0 ]; then
    exec sudo DUCK_SSH_MODE="${DUCK_SSH_MODE:-}" bash "$0" "$@"
fi
ssh_mode="${DUCK_SSH_MODE:-enable}"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --enable-ssh) ssh_mode=enable ;;
        --disable-ssh) ssh_mode=disable ;;
        --keep-ssh) ssh_mode=keep ;;
        *)
            echo "Unknown option: $1 (supported: --enable-ssh, --disable-ssh, --keep-ssh)" >&2
            exit 2
            ;;
    esac
    shift
done
case "$ssh_mode" in
    enable|disable|keep) ;;
    *)
        echo "Invalid DUCK_SSH_MODE=$ssh_mode (expected enable, disable, or keep)." >&2
        exit 2
        ;;
esac
app_root="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
if [ "$(uname -s)" != Linux ] || [ "$(uname -m)" != aarch64 ]; then
    echo 'Run on the UNO Q host after importing the App.' >&2
    exit 1
fi
if ! id arduino >/dev/null 2>&1; then
    echo 'The arduino Linux account is required.' >&2
    exit 1
fi
if [ "$(id -u arduino)" != 1000 ]; then
    echo 'Arduino App CLI requires the arduino account to have UID 1000.' >&2
    exit 1
fi
python3 -c 'import platform; from pathlib import Path; assert "VERSION_ID=\"13\"" in Path("/etc/os-release").read_text(), "UNO Q Debian 13 is required"'
python3 - "$app_root" <<'PY'
import json, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / 'tools/ai-support'))
from install_preflight import require_stopped
result = subprocess.run(['runuser', '-u', 'arduino', '--', 'arduino-app-cli', 'app', 'list', '--format', 'json'],
                        check=True, capture_output=True, text=True)
apps = json.loads(result.stdout).get('apps', [])
require_stopped(apps)
PY
python3 - "$app_root" <<'PY'
import pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root / 'python'))
from voice_config import VoiceConfig
region = VoiceConfig(root / 'data/voice_config.json').region_status()
if not region['configured']:
    print('Choose China/International in the cockpit AI binding panel after the first Run.')
PY
if [ -f "$app_root/release.yaml" ]; then
    # App CLI installed the frozen Python environment and STM32 firmware.
    runuser -u arduino -- python3 "$app_root/tools/ai-support/release_firmware.py" "$app_root"
else
    runuser -u arduino -- python3 "$app_root/tools/configure-ai-python.py"
    # Resolve pinned dependencies and check the compiled ELF before changing services.
    runuser -u arduino -- python3 "$app_root/tools/prepare-ai-sketch.py"
fi
apt-get update
apt-get install -y --no-upgrade python3-dbus python3-dbus-next python3-gi python3-evdev libsdl2-2.0-0 bluez network-manager ethtool alsa-utils v4l-utils libopus0 libportaudio2
install -d -m 0755 -o arduino -g arduino "$app_root/data"
install -d -m 0700 -o arduino -g arduino "$app_root/data/voice-state"
python3 "$app_root/tools/prepare-ai-native.py"
# Root code is read-only to the App user. BLE exposes only Wi-Fi provisioning;
# the Unix socket adds a fixed advertisement toggle to the existing operations.
support_dir=/usr/local/lib/xgoduck-ai-support
install -d -m 0755 "$support_dir"
install -m 0644 "$app_root/python/vendor/luwu_os/LICENSE" "$support_dir/LICENSE-luwu-os"
for file in server.py input_reader.py bluez_config.py gamecontrollerdb.txt unitree_remote.py usb_role.py; do
    install -m 0644 "$app_root/tools/gamepad/$file" "$support_dir/$file"
done
python3 "$support_dir/bluez_config.py"
kernel="$(uname -r)"
if modinfo -k "$kernel" hid-nintendo >/dev/null 2>&1; then
    install -d -m 0755 /etc/modules-load.d
    printf 'hid-nintendo\n' > /etc/modules-load.d/duck-nintendo.conf
    modprobe hid-nintendo || true
else
    case "$kernel" in
        7.0.*)
            if [ ! -f "/lib/modules/$kernel/build/Makefile" ] || ! command -v make >/dev/null 2>&1 || ! command -v gcc >/dev/null 2>&1; then
                apt-get install -y --no-upgrade "linux-headers-$kernel" make gcc || true
            fi
            if [ -f "/lib/modules/$kernel/build/Makefile" ] && command -v make >/dev/null 2>&1 && command -v gcc >/dev/null 2>&1; then
                sh "$app_root/tools/gamepad/install-nintendo-driver.sh" || \
                    echo 'Warning: Switch Pro hid-nintendo build failed; run sudo sh tools/gamepad/install-nintendo-driver.sh manually.' >&2
            else
                echo "Warning: linux-headers-$kernel or make/gcc unavailable; skipping Switch Pro hid-nintendo driver." >&2
            fi
            ;;
    esac
fi
for file in ai_server.py audio_caps.py blufi.py provisioning.py usb_prepare.py sketch_cache.py release_firmware.py; do
    install -m 0644 "$app_root/tools/ai-support/$file" "$support_dir/$file"
done
python3 - "$app_root" <<'PY'
import json, os, pathlib, pwd, re, shutil, subprocess, sys
root = pathlib.Path(sys.argv[1])
state = root / 'data/voice-state'
account = pwd.getpwnam('arduino')
identity = state / 'device-id'
if not identity.exists():
    mac = None
    for path in pathlib.Path('/sys/firmware/devicetree/base').rglob('local-mac-address'):
        if 'wifi' in str(path).lower() or 'wlan' in str(path).lower():
            raw = path.read_bytes()
            if len(raw) == 6 and any(raw):
                mac = ':'.join(f'{b:02x}' for b in raw)
                break
    if not mac and shutil.which('ethtool'):
        result = subprocess.run(['ethtool', '-P', 'wlan0'], text=True, capture_output=True)
        match = re.search(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', result.stdout.lower())
        if match and match[0] != '00:00:00:00:00:00':
            mac = match[0]
    if mac:
        identity.write_text(mac + '\n')
        identity.chmod(0o600)
        os.chown(identity, account.pw_uid, account.pw_gid)
        print('Cloud device identity:', mac)
    else:
        print('Factory MAC unavailable; App will create and retain a private device identity.')
old = pathlib.Path(account.pw_dir) / '.config/duck-device-test/doubao.json'
target = state / 'doubao.json'
if old.is_file() and not target.exists():
    shutil.copyfile(old, target)
    target.chmod(0o600)
    os.chown(target, account.pw_uid, account.pw_gid)
    print('Copied existing Doubao settings without changing the original.')
sys.path.insert(0, str(root / 'python'))
os.environ['DUCK_DATA_DIR'] = str(root / 'data')
from audio_devices import device_identity
cloud_id = device_identity()
os.chown(identity, account.pw_uid, account.pw_gid)
sys.path.insert(0, str(root / 'tools/ai-support'))
from install_config import write_units
write_units(root, cloud_id)
PY
systemctl daemon-reload
if [ -w /sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq ]; then
    printf 'w /sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq - - - - 1305600\n' > /etc/tmpfiles.d/xgoduck-cpufreq.conf
    systemd-tmpfiles --create /etc/tmpfiles.d/xgoduck-cpufreq.conf || true
fi
# Retire the previous Duck boot policies before enabling USB detection.
for unit in duck-gamepad.service duck-usb-device.service duck-usb-host.service \
            xgoduck-ai-usb-host.service xgoduck-ai-usb-device.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
        systemctl disable --now "$unit"
    fi
done
systemctl enable xgoduck-ai-usb-startup.service xgoduck-ai-hardware.service
systemctl restart xgoduck-ai-usb-startup.service
systemctl restart xgoduck-ai-hardware.service
runuser -u arduino -- arduino-app-cli properties set default "$app_root"
systemctl enable arduino-app-cli.service
case "$ssh_mode" in
    keep)
        echo 'SSH / Network Mode: left unchanged (keep).'
        ;;
    enable)
        # USB installation and Duck startup do not depend on SSH or mDNS.
        enable_network_unit() {
            local unit="$1"
            systemctl cat "$unit" >/dev/null 2>&1 || return 1
            # Some UNO Q images skip sshd-keygen.service on first use.
            # Keep the board's identity even if it has only one host key.
            if [ "$unit" = ssh.service ] && [ -r /etc/ssh ] && [ -x /etc/ssh ] &&
                    ! compgen -G '/etc/ssh/ssh_host_*_key' >/dev/null; then
                ssh-keygen -A || return 1
            fi
            systemctl enable --now "$unit"
        }
        for unit in ssh.service avahi-daemon.service; do
            if enable_network_unit "$unit"; then
                echo "Enabled $unit."
            else
                echo "Warning: Could not enable $unit. Continuing Duck installation. Check journalctl -u $unit." >&2
            fi
        done
        ;;
    disable)
        for unit in ssh.service avahi-daemon.service; do
            if systemctl cat "$unit" >/dev/null 2>&1; then
                systemctl disable --now "$unit"
            fi
        done
        echo 'SSH / Network Mode: disabled (ssh.service + avahi-daemon.service).'
        ;;
esac
# The old media service must not reclaim port 9528 after a reboot.
arduino_uid="$(id -u arduino)"
if [ -S "/run/user/$arduino_uid/bus" ]; then
    runuser -u arduino -- env XDG_RUNTIME_DIR="/run/user/$arduino_uid" systemctl --user disable --now duck-device-test.service 2>/dev/null || true
fi
bash "$app_root/tools/install-mobile-web.sh"
echo 'Support and default App installed. On next boot XGO Duck AI starts automatically.'
echo 'Mobile cockpit is available at http://<board-ip>/ on port 80.'
echo 'USB startup detection keeps Host for a camera or audio device. Use the cockpit over Wi-Fi to switch manually.'
if [ -f "$app_root/release.yaml" ]; then
    echo 'STM32 release firmware is ready. App CLI uploads it directly at startup.'
else
    echo 'MCU compile and ELF checks passed. First Run still needs internet for container/Python dependencies.'
fi
echo 'After the first successful Run, verify an offline cold boot.'
