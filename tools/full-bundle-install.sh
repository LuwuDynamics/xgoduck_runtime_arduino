#!/bin/bash
# Canonical install.sh staged at the root of xgoduck-ai-unoq-full.zip.
# Usage:
#   bash install.sh                  # Install and enable SSH / Network Mode (default)
#   bash install.sh --enable-ssh     # Explicitly enable ssh.service + avahi-daemon.service
#   bash install.sh --disable-ssh    # Disable ssh.service + avahi-daemon.service (production)
#   bash install.sh --keep-ssh       # Leave existing host SSH state unchanged
set -euo pipefail

ssh_mode="${DUCK_SSH_MODE:-enable}"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --enable-ssh) ssh_mode=enable ;;
        --disable-ssh) ssh_mode=disable ;;
        --keep-ssh) ssh_mode=keep ;;
        -h|--help)
            cat <<'USAGE'
Usage: bash install.sh [--enable-ssh | --disable-ssh | --keep-ssh]

Options (or set DUCK_SSH_MODE=enable|disable|keep):
  --enable-ssh   Enable SSH / Network Mode (ssh.service + avahi-daemon.service) [default]
  --disable-ssh  Disable SSH / Network Mode for locked-down production units
  --keep-ssh     Leave the host's current SSH / Network Mode state unchanged
USAGE
            exit 0
            ;;
        *)
            echo "Unknown option: $1 (run bash install.sh --help)" >&2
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

bundle="$(cd -- "$(dirname -- "$0")" && pwd -P)"
shopt -s nullglob
releases=("$bundle"/*.ard)
shopt -u nullglob
if [ "${#releases[@]}" -ne 1 ]; then
    echo "Expected exactly one .ard release archive in $bundle (found ${#releases[@]})." >&2
    exit 1
fi
release="${releases[0]}"
release_stem="$(basename "$release" .ard)"
app_root="/var/lib/arduino-app-cli/releases/$release_stem"
receipt="$app_root/.xgoduck-full-install.sha256"

if [ "$(id -un)" != arduino ] || [ "$(id -u)" != 1000 ] || [ "$(uname -m)" != aarch64 ]; then
    echo 'Run as arduino (UID 1000) on the Arduino UNO Q ARM64 board.' >&2
    exit 1
fi
. /etc/os-release
if [ "$ID" != debian ] || [ "$VERSION_ID" != 13 ]; then
    echo 'This package requires the official Debian 13 image.' >&2
    exit 1
fi
if [ -n "$(docker ps -q --filter label=cc.arduino.app.main=true)" ]; then
    echo 'Stop the running Arduino App before installing.' >&2
    exit 1
fi
(cd "$bundle" && sha256sum -c --quiet SHA256SUMS)
release_sha=$(sha256sum "$release" | cut -d ' ' -f 1)
if [ -e "$app_root" ] && { [ ! -f "$receipt" ] || [ "$(cat "$receipt")" != "$release_sha" ]; }; then
    echo "A release already exists at $app_root. Move or remove it before installing this bundle." >&2
    exit 1
fi

sudo -v
apt_state=$(mktemp -d /var/tmp/xgoduck-apt.XXXXXX)
trap 'sudo -n rm -rf -- "$apt_state" || true' EXIT
chmod 0755 "$apt_state"
mkdir -p "$apt_state/lists" "$apt_state/archives" "$apt_state/repo"
install -m 0644 "$bundle/debs/Packages" "$bundle/debs/"*.deb "$apt_state/repo/"
repo=$(python3 -c 'import sys; from pathlib import Path; print(Path(sys.argv[1]).as_uri())' "$apt_state/repo")
printf 'deb [trusted=yes] %s ./\n' "$repo" > "$apt_state/bundle.list"
cat > "$apt_state/apt.conf" <<APT
Dir::Etc::sourcelist "$apt_state/bundle.list";
Dir::Etc::sourceparts "-";
Dir::State::lists "$apt_state/lists";
Dir::Cache::archives "$apt_state/archives";
Dir::Cache::pkgcache "$apt_state/pkgcache.bin";
Dir::Cache::srcpkgcache "$apt_state/srcpkgcache.bin";
Acquire::Languages "none";
Acquire::Retries "0";
Dpkg::Use-Pty "0";
APT
apt_env=("APT_CONFIG=$apt_state/apt.conf" DEBIAN_FRONTEND=noninteractive)

echo 'Preparing the local Debian and Arduino packages.'
sudo -n env "${apt_env[@]}" apt-get update
required_cli=()
for package in arduino-app-cli=0.14.1 arduino-router=0.11.0 arduino-cli=1.5.1; do
    name=${package%=*}
    required=${package#*=}
    current=$(dpkg-query -W -f='${Version}' "$name" 2>/dev/null || true)
    if [ -z "$current" ] || dpkg --compare-versions "$current" lt "$required"; then
        required_cli+=("$package")
    fi
done
if (("${#required_cli[@]}")); then
    sudo -n env "${apt_env[@]}" apt-get -y --no-remove install "${required_cli[@]}"
fi
cli_version=$(dpkg-query -W -f='${Version}' arduino-app-cli)
# Read all CLI output so a successful match cannot trigger SIGPIPE under pipefail.
if ! arduino-app-cli version | grep -Fx "daemon version: $cli_version" >/dev/null; then
    sudo -n systemctl restart arduino-app-cli.service
fi
arduino-app-cli app install --help | grep -F -- '--no-prepare' >/dev/null

image=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image"])' "$bundle/image.json")
image_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image_id"])' "$bundle/image.json")
image_installed() {
    [ "$(docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$image" 2>/dev/null || true)" = "$image_id linux/arm64" ]
}
if image_installed; then
    echo "Reusing $image."
else
    echo "Importing $image from the local archive."
    docker load --input "$bundle/runner.tar"
    image_installed
fi

if [ ! -f "$receipt" ]; then
    echo 'Installing the frozen Arduino release.'
    arduino-app-cli --format json app install --yes --no-prepare "$release"
    test -s "$app_root/.cache/sketch.fw"
    printf '%s\n' "$release_sha" > "$receipt"
fi

python3 - "$bundle" "$app_root" <<'PY'
import importlib.util
from pathlib import Path
import sys

bundle, app = map(Path, sys.argv[1:])
tools = bundle / 'upload-tools'
spec = importlib.util.spec_from_file_location('firmware_tools', tools / 'firmware-tools.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
installer.ensure(app / '.cache/sketch.fw', None, lambda *args, **kwargs: None, lambda: None, local_tools=tools)
print('STM32 upload tools ready.')
PY

sudo -v
sudo -n env "${apt_env[@]}" DUCK_SSH_MODE="$ssh_mode" bash "$app_root/tools/install-ai-support.sh"
case "$ssh_mode" in
    keep)
        echo 'SSH / Network Mode: left unchanged (keep).'
        ;;
    enable)
        for unit in ssh.service avahi-daemon.service; do
            if sudo -n systemctl cat "$unit" >/dev/null 2>&1; then
                sudo -n systemctl enable --now "$unit"
            fi
        done
        echo 'SSH / Network Mode: enabled (ssh.service + avahi-daemon.service).'
        ;;
    disable)
        for unit in ssh.service avahi-daemon.service; do
            if sudo -n systemctl cat "$unit" >/dev/null 2>&1; then
                sudo -n systemctl disable --now "$unit"
            fi
        done
        echo 'SSH / Network Mode: disabled (ssh.service + avahi-daemon.service).'
        ;;
esac
sudo -n bash "$app_root/tools/router-2m.sh"
echo 'Starting XGO Duck AI from local artifacts.'
time -p arduino-app-cli app start --no-prepare "$app_root"
echo 'XGO Duck AI is set as the default Arduino App.'
