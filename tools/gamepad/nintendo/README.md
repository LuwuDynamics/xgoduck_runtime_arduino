# Vendored Linux v7.0 `hid-nintendo` Driver Sources

Upstream source: Linux kernel `v7.0` (`drivers/hid/hid-nintendo.c` and `drivers/hid/hid-ids.h`, GPL-2.0) from:
- https://github.com/torvalds/linux/tree/v7.0/drivers/hid

Checksums are pinned in `SHA256SUMS` and verified by `../install-nintendo-driver.sh` before compiling against `/lib/modules/$(uname -r)/build`.
Keeping these two files in-tree avoids runtime downloads from GitHub on offline or restricted networks.
