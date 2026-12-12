# BC-250 hibernation

Use `systemctl hibernate`. Hibernate saves to `/swapfile` and powers
off. On Btrfs, create the uncompressed swapfile with
`btrfs filesystem mkswapfile`; the helper gets the resume offset with
`btrfs inspect-internal map-swapfile -r` rather than `filefrag`.
Use the power button or Wake-on-LAN to start the machine again.
S3 suspend keeps its existing configuration.

The pacman hooks in `/etc/pacman.d/hooks` snapshot the running CachyOS
BC-250 or LTS kernel before replacing that kernel package. They keep the
first snapshot for that boot, even across multiple updates. The EFI
files are in `/boot/bc250-hibernate/`; a module backup and the boot ID
are in `/var/lib/bc250-hibernate/`. If necessary, the post-transaction
hook restores runtime modules to the old release directory, without
copying kernel package-identity files or build headers.

The Rust helper is installed as `/usr/local/libexec/bc250-hibernate`.
It verifies the kernel/initramfs and active swapfile, calculates the
swapfile offset in kernel pages, and selects a temporary systemd-boot
entry for one boot. The normal boot default and its recovery fallback
are unchanged. Do not select another boot entry or power into another
OS with the same filesystem while a hibernation image exists.

On this board use ACPI platform hibernation, unbind HPET before saving
the image, and keep AMDGPU and NVMe polling off in the resume
bootstrap kernel only. The restored desktop still uses AMDGPU and the
original NVMe settings. If S3 has left CPUs offline, reboot before
hibernating.

Use `systemctl hibernate` rather than switching the existing BC-250 S3
helper to its own hibernation mode: that mode calls the image writer
directly and does not select the preserved kernel.

The swaybar tile is hidden unless the installed kernel image differs
from the running boot's saved image. A hibernation resume retains that
boot ID; the cleanup service removes the snapshot after a fresh boot.

Build and test on the host:

```sh
rustc --edition 2024 -D warnings --test keep.rs -o keep-tests
./keep-tests
rustc --edition 2024 -D warnings -O keep.rs -o bc250-hibernate
```
