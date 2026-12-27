#!/bin/sh
# Switch Pro / Joy-Con kernel driver (hid-nintendo) installer for UNO Q Linux 7.0.
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run with sudo.' >&2; exit 1; }
kernel=$(uname -r)
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
vendored_dir="$script_dir/nintendo"

ensure_autoload() {
    install -d -m 0755 /etc/modules-load.d
    printf 'hid-nintendo\n' > /etc/modules-load.d/duck-nintendo.conf
}

if modinfo -k "$kernel" hid-nintendo >/dev/null 2>&1; then
    ensure_autoload
    modprobe hid-nintendo
    exit 0
fi

case "$kernel" in
    7.0.*) ;;
    *) echo "This installer is pinned to Linux 7.0 (running $kernel). Review driver compatibility for this kernel." >&2; exit 1 ;;
esac

if [ ! -f "/lib/modules/$kernel/build/Makefile" ] || ! command -v make >/dev/null 2>&1 || ! command -v gcc >/dev/null 2>&1; then
    echo "Install matching kernel headers and build tools first: sudo apt-get install -y linux-headers-$kernel make gcc" >&2
    exit 1
fi

build_dir=$(mktemp -d /tmp/duck-nintendo.XXXXXX)
trap 'rm -rf "$build_dir"' EXIT
cd "$build_dir"

if [ -f "$vendored_dir/hid-nintendo.c" ] && [ -f "$vendored_dir/hid-ids.h" ]; then
    cp "$vendored_dir/hid-nintendo.c" "$vendored_dir/hid-ids.h" .
else
    base=https://raw.githubusercontent.com/torvalds/linux/v7.0/drivers/hid
    curl -fL --connect-timeout 15 --max-time 60 "$base/hid-nintendo.c" -o hid-nintendo.c
    curl -fL --connect-timeout 15 --max-time 60 "$base/hid-ids.h" -o hid-ids.h
fi

cat > SHA256SUMS <<'SUMS'
6b71cb4925c9eea5f98d0f02c41bba85f6bb6bda242a6ee27d57ce2b79db2975  hid-nintendo.c
a88d22bed0835d0b12d2ade286e9f562fcdb2dcebe2db380ab6b3c3ea8ad7838  hid-ids.h
SUMS
sha256sum -c SHA256SUMS
printf 'obj-m += hid-nintendo.o\n' > Makefile
make -j1 -C "/lib/modules/$kernel/build" M="$build_dir" modules
install -D -m 0644 hid-nintendo.ko "/lib/modules/$kernel/updates/duck/hid-nintendo.ko"
ensure_autoload
depmod -a
modprobe hid-nintendo
