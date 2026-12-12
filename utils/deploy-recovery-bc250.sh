#!/usr/bin/env bash
set -euo pipefail

# Executed as root on BC250; the ISO arrives on stdin.
device=/dev/nvme0n1p3
partuuid=37c76309-0c7b-412c-85d8-40c5010661c3
esp=/boot
esp_uuid=00dd4a68-ef08-42e0-849e-036c2c708ad1
label=NIXOS_TROUBLESHOOT
entry=nixos-troubleshooting.conf
lock=/run/lock/i4-recovery.lock
identity_mount=/var/lib/bc250-recovery-ssh

fail() { echo "$*" >&2; exit 1; }

matches_recovery_identity() {
    local mount_info pubkey algorithm blob hash
    mount_info=$(findmnt -rn -o FSTYPE,OPTIONS --mountpoint "$identity_mount") || return 1
    [[ $mount_info == 'ext4 '* && ",${mount_info#ext4 }," == *,ro,* ]] || return 1
    pubkey=$(ssh-keygen -y -P '' -f "$identity_mount/ssh_host_ecdsa_key") || return 1
    read -r algorithm blob _ <<<"$pubkey"
    [[ $algorithm == ecdsa-sha2-nistp384 && -n $blob ]] || return 1
    hash=$(printf '%s %s' "$algorithm" "$blob" | sha256sum)
    grep -Eq "^options .*[[:space:]]i4\\.bc250-recovery-ssh=${hash%% *}([[:space:]]|$)" "$1"
}

extract_boot() {
    local iso=$1 dest=$2 id=$3 grub kernel placeholder options initrd extra
    grub=$(bsdtar -xOf "$iso" EFI/BOOT/grub.cfg)
    # Use the normal ISO entry, not its copy-to-RAM or nomodeset variants.
    read -r _ kernel placeholder options <<<"$(awk '$1 == "linux" {print; exit}' <<<"$grub")"
    read -r _ initrd extra <<<"$(awk '$1 == "initrd" {print; exit}' <<<"$grub")"
    kernel=${kernel#/}; kernel=${kernel/\/\//\/}
    initrd=${initrd#/}; initrd=${initrd/\/\//\/}
    [[ $kernel =~ ^boot/nix/store/[a-zA-Z0-9._+-]+/bzImage$ &&
       $initrd =~ ^boot/nix/store/[a-zA-Z0-9._+-]+/initrd$ && -z $extra &&
       $placeholder == '${isoboot}' &&
       $options =~ ^init=/nix/store/[a-zA-Z0-9._+-]+/init[[:space:]] &&
       $options =~ [[:space:]]root=fstab([[:space:]]|$) ]] ||
        fail "Unexpected recovery ISO boot entry; refusing to write the partition."
    bsdtar -xOf "$iso" "$kernel" > "$dest/vmlinuz"
    bsdtar -xOf "$iso" "$initrd" > "$dest/initrd"
    [[ -s $dest/vmlinuz && -s $dest/initrd ]] || fail "Missing kernel or initrd in the ISO."
    printf 'title NixOS emergency recovery\nlinux /nixos-recovery/%s/vmlinuz\ninitrd /nixos-recovery/%s/initrd\noptions %s\n' \
        "$id" "$id" "$options"
}

check_partition() {
    local mounts
    [[ -b $device && $(lsblk -dnro PARTUUID "$device") == "$partuuid" &&
       $(lsblk -dno PARTLABEL "$device") == 'NixOS recovery' &&
       $(blockdev --getsize64 "$device") == 4294967296 ]] ||
        fail "The expected 4 GiB NixOS recovery partition is not at $device."
    mounts=$(lsblk -dnro MOUNTPOINTS "$device")
    [[ $(lsblk -dnro RO "$device") == 0 && -z $mounts ]] &&
        ! compgen -G "/sys/class/block/${device##*/}/holders/*" >/dev/null ||
        fail "The recovery partition is mounted, in use, or read-only."
    [[ $(blkid -p -s LABEL -o value "$device") == "$label" &&
       $(blkid -p -s TYPE -o value "$device") == iso9660 ]] ||
        fail "$device does not contain the expected NixOS recovery filesystem."
}

check_esp() {
    local esp_device
    esp_device=$(findmnt -rn -o SOURCE --mountpoint "$esp")
    [[ $esp_device == /dev/nvme0n1p1 &&
       $(lsblk -dnro PARTUUID "$esp_device") == "$esp_uuid" ]] ||
        fail "The expected EFI partition is not at $esp."
}

check_devices() {
    check_partition
    check_esp
    [[ -f $esp/loader/entries/$entry ]] || fail "The existing recovery boot entry is missing."
}

# Called under a private mount namespace. Neither filesystem is mounted writable.
read_status() {
    local config="$esp/loader/entries/$entry" boot=mismatch kernel initrd options system etc keys
    exec 9>>"$lock"
    flock -sn 9 || fail "A recovery deployment is running."
    check_partition
    check_esp
    scratch=$(mktemp -d)
    cleanup_status() {
        umount "$scratch/store" 2>/dev/null || :
        umount "$scratch/iso" 2>/dev/null || :
        rm -f -- "$scratch"/{entry,vmlinuz,initrd}
        rmdir "$scratch"/{store,iso} "$scratch" 2>/dev/null || :
    }
    trap cleanup_status EXIT
    mkdir "$scratch/iso" "$scratch/store"
    mount -t iso9660 -o ro,nosuid,nodev,noexec "$device" "$scratch/iso"
    mount -t squashfs -o loop,ro,nosuid,nodev,noexec "$scratch/iso/nix-store.squashfs" "$scratch/store"
    extract_boot "$device" "$scratch" check > "$scratch/entry"

    options=$(sed -n 's/^options //p' "$scratch/entry")
    system=${options#init=/nix/store/}
    system=${system%%/init *}
    etc=$(readlink "$scratch/store/$system/etc")
    [[ $etc =~ ^/nix/store/[a-zA-Z0-9._+-]+/etc$ ]] || fail "Unexpected recovery etc store path."
    keys=$(readlink "$scratch/store/${etc#/nix/store/}/ssh/authorized_keys.d/ilma4")
    [[ $keys =~ ^/nix/store/[a-zA-Z0-9._+-]+$ ]] || fail "Unexpected recovery authorized_keys store path."

    if [[ -f $config ]]; then
        kernel=$(awk '$1 == "linux" {print $2}' "$config")
        initrd=$(awk '$1 == "initrd" {print $2}' "$config")
        if [[ $kernel =~ ^/nixos-recovery/([a-zA-Z0-9_+-][a-zA-Z0-9._+-]*/)?vmlinuz$ &&
              $initrd =~ ^/nixos-recovery/([a-zA-Z0-9_+-][a-zA-Z0-9._+-]*/)?initrd$ ]] &&
            matches_recovery_identity "$scratch/entry" &&
            diff -Z <(grep '^options ' "$scratch/entry") <(grep '^options ' "$config") >/dev/null &&
            cmp -s "$scratch/vmlinuz" "$esp$kernel" &&
            cmp -s "$scratch/initrd" "$esp$initrd"; then
            boot=match
        fi
    fi
    printf '%s\n%s\n' "$(cat "$scratch/iso/version.txt")" "$boot"
    cat "$scratch/store/${keys#/nix/store/}"
}

main() {
    local digest=${1:-} size=${2:-} image_dir
    iso_dir='' boot_stage='' entry_stage=''
    [[ $EUID == 0 && $digest =~ ^[0-9a-f]{64}$ && $size =~ ^[1-9][0-9]{0,9}$ ]] ||
        fail "Expected root, the ISO SHA-256 digest and the ISO size."
    (( size <= 4294967296 )) || fail "The ISO does not fit the recovery partition."
    exec 9>>"$lock"
    flock -n 9 || fail "Another recovery deployment is running."
    check_devices

    cleanup() {
        [[ -z $iso_dir ]] || rm -rf -- "$iso_dir"
        [[ -z $boot_stage ]] || rm -rf -- "$boot_stage"
        [[ -z $entry_stage ]] || rm -f -- "$entry_stage"
    }
    trap cleanup EXIT
    umask 077
    iso_dir=$(mktemp -d /var/tmp/i4-recovery.XXXXXXXX)
    head -c "$((size + 1))" > "$iso_dir/recovery.iso"
    [[ $(stat -c %s "$iso_dir/recovery.iso") == "$size" ]] || fail "Incomplete or oversized ISO upload."
    printf '%s  %s\n' "$digest" "$iso_dir/recovery.iso" | sha256sum --check
    [[ $(blkid -p -s LABEL -o value "$iso_dir/recovery.iso") == "$label" &&
       $(blkid -p -s TYPE -o value "$iso_dir/recovery.iso") == iso9660 ]] ||
        fail "Not a NixOS troubleshooting ISO."

    mkdir -p -- "$esp/nixos-recovery"
    boot_stage=$(mktemp -d "$esp/nixos-recovery/.stage.XXXXXXXX")
    entry_stage=$(mktemp "$esp/loader/entries/.nixos-recovery.XXXXXXXX")
    extract_boot "$iso_dir/recovery.iso" "$boot_stage" "$digest" > "$entry_stage"
    matches_recovery_identity "$entry_stage" ||
        fail "The ISO must pin the live read-only BC250 recovery SSH host key."
    image_dir="$esp/nixos-recovery/$digest"
    if [[ -d $image_dir ]]; then
        cmp "$boot_stage/vmlinuz" "$image_dir/vmlinuz"
        cmp "$boot_stage/initrd" "$image_dir/initrd"
    else
        mv -T -- "$boot_stage" "$image_dir"
    fi
    sync -f "$esp"
    check_devices
    dd if="$iso_dir/recovery.iso" of="$device" bs=4M conv=fsync status=progress
    cmp -n "$size" "$iso_dir/recovery.iso" "$device"
    mv -T -- "$entry_stage" "$esp/loader/entries/$entry"
    sync -f "$esp"
    echo "Verified $device and installed the matching $entry."
}

if [[ $0 == status-recovery-bc250 ]]; then
    read_status
elif [[ $0 == deploy-recovery-bc250 || ${BASH_SOURCE[0]:-} == "$0" ]]; then
    main "$@"
fi
