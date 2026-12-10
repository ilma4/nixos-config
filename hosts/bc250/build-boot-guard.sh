#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 ]]; then
    echo "Usage: $0 OUTPUT.cpio" >&2
    exit 2
fi

units=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/system/etc/systemd/system" && pwd)
output=$(realpath -m -- "$1")
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

dest=$stage/etc/systemd/system
install -Dm644 "$units/bc250-boot-failed.service" "$dest/bc250-boot-failed.service"
install -Dm644 "$units/bc250-boot-deadline.timer" "$dest/bc250-boot-deadline.timer"
install -Dm644 "$units/emergency.target.d/60-bc250-boot-guard.conf" \
    "$dest/emergency.target.d/60-bc250-boot-guard.conf"
failure_dropin=$units/systemd-fsck@.service.d/60-bc250-boot-guard.conf
install -Dm644 "$failure_dropin" "$dest/systemd-fsck@.service.d/60-bc250-boot-guard.conf"
install -Dm644 "$failure_dropin" "$dest/sysroot.mount.d/60-bc250-boot-guard.conf"
mkdir "$dest/initrd.target.wants"
ln -s ../bc250-boot-deadline.timer "$dest/initrd.target.wants/bc250-boot-deadline.timer"

cd "$stage"
find etc -print0 | LC_ALL=C sort -z | cpio --null --create --format=newc --owner=0:0 > "$output"
