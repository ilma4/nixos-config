#!/usr/bin/env bash
set -euo pipefail

# Executed as root in a private mount namespace on BC250.
disk=/dev/nvme0n1
device=${disk}p3
partuuid=37c76309-0c7b-412c-85d8-40c5010661c3
esp=/boot
esp_uuid=00dd4a68-ef08-42e0-849e-036c2c708ad1
label=NIXOS_TROUBLESHOOT
entry=nixos-troubleshooting.conf
lock=/run/lock/i4-recovery.lock
identity_device=${disk}p4
identity_uuid=f7feeb78-9e57-4361-b03a-ae9d4a8bb19b
identity_partlabel='BC250 recovery SSH'
identity_label=bc250-recovery
identity_size=67108864

fail() { echo "$*" >&2; exit 1; }

read_lsblk() {
    local dev=$1 cols=$2 line key val
    LSBLK_PARTUUID='' LSBLK_PARTLABEL='' LSBLK_MOUNTPOINTS='' LSBLK_RO=''
    line=$(lsblk -dnP -o "$cols" "$dev") || return
    [[ -n $line ]] || fail "Empty lsblk output for $dev."
    while [[ $line =~ ^([A-Z]+)=\"(([^\"\\]|\\.)*)\"[[:space:]]*(.*)$ ]]; do
        key=${BASH_REMATCH[1]}
        val=${BASH_REMATCH[2]}
        line=${BASH_REMATCH[4]}
        case $key in
            PARTUUID) LSBLK_PARTUUID=$val ;;
            PARTLABEL) LSBLK_PARTLABEL=$val ;;
            MOUNTPOINTS) LSBLK_MOUNTPOINTS=$val ;;
            RO) LSBLK_RO=$val ;;
        esac
    done
    [[ -z $line ]] || fail "Unexpected lsblk output for $dev."
}

read_blkid() {
    local dev=$1 output line status=0
    BLKID_TYPE='' BLKID_LABEL=''
    output=$(blkid -p -o export "$dev") || status=$?
    ((status == 0)) || return "$status"
    while IFS= read -r line; do
        case $line in
            TYPE=*) BLKID_TYPE=${line#TYPE=} ;;
            LABEL=*) BLKID_LABEL=${line#LABEL=} ;;
        esac
    done <<<"$output"
}

check_identity_partition() {
    [[ -b $identity_device ]] &&
        read_lsblk "$identity_device" PARTUUID,PARTLABEL,MOUNTPOINTS &&
        [[ $LSBLK_PARTUUID == "$identity_uuid" &&
           $LSBLK_PARTLABEL == "$identity_partlabel" &&
           $(blockdev --getsize64 "$identity_device") == "$identity_size" ]] ||
        fail "The expected 64 MiB BC250 recovery SSH partition is not at $identity_device."
    [[ -z $LSBLK_MOUNTPOINTS ]] || fail "$identity_device is mounted. Unmount it before proceeding."
    ! compgen -G "/sys/class/block/${identity_device##*/}/holders/*" >/dev/null ||
        fail "$identity_device is in use."
}

create_identity_partition() {
    local table start sectors=$((identity_size / 512))
    # Keep cooperating partitioning tools out between checking slot 4 and
    # writing it. Let udev reopen the disk before waiting for its events.
    exec 8<"$disk"
    flock -xn 8 || fail "The partition table on $disk is busy."
    table=$(sfdisk --dump "$disk") || fail "Could not read the partition table on $disk."
    grep -qx 'label: gpt' <<<"$table" &&
        grep -qx 'sector-size: 512' <<<"$table" ||
        fail "Expected a GPT disk with 512-byte logical sectors."
    if grep -q "^$identity_device[[:space:]]*:" <<<"$table"; then
        fail "$identity_device already exists in GPT but is not available. Reboot and retry."
    fi
    if grep -Fiq -- "$identity_uuid" <<<"$table"; then
        fail "The recovery SSH partition UUID is already in use on $disk."
    fi
    start=$(lsblk -dnro START "$device")
    [[ $start =~ ^[0-9]+$ ]] && ((start > sectors)) ||
        fail "Could not locate the gap immediately before the recovery ISO partition."
    # p4 occupies the 64 MiB gap immediately before p3. sfdisk checks for
    # overlaps; never force a write or move/resize any existing partition.
    printf 'start=%s, size=%s, type=L, uuid=%s, name="%s"\n' \
        "$((start - sectors))" "$sectors" "$identity_uuid" "$identity_partlabel" |
        sfdisk --quiet --lock=no --no-reread --no-tell-kernel \
            --wipe never --wipe-partitions never -N 4 "$disk" >&2 ||
        fail "Could not create $identity_device without modifying the existing partitions."
    exec 8<&-
    partx --add --nr 4 "$disk"
    udevadm settle --timeout=10
}

identity_filesystem() {
    read_blkid "$identity_device" || return
    [[ $BLKID_TYPE == ext4 && $BLKID_LABEL == "$identity_label" ]]
}

ensure_identity_partition() {
    local status=0
    [[ -e $identity_device ]] || create_identity_partition
    check_identity_partition
    identity_filesystem || status=$?
    if ((status == 2)); then
        # A deleted GPT entry may still cover the original filesystem. Only
        # format when probing finds no signatures at all (including non-FS ones).
        status=0
        blkid -p "$identity_device" >/dev/null || status=$?
        ((status == 2)) || fail "Refusing to format $identity_device: it is not blank."
        mkfs.ext4 -L "$identity_label" "$identity_device" </dev/null >&2
    elif ((status != 0)); then
        fail "$identity_device does not contain the expected recovery SSH filesystem."
    fi
}

public_from_private() {
    local key=$1 pubkey algorithm blob
    [[ -f $key && ! -L $key && $(stat -c '%u:%a' "$key") =~ ^0:(400|600)$ ]] ||
        fail "The recovery SSH private key is missing or not a root-owned private file."
    pubkey=$(ssh-keygen -y -P '' -f "$key") || fail "Could not read the recovery SSH private key."
    read -r algorithm blob _ <<<"$pubkey"
    [[ $algorithm == ecdsa-sha2-nistp384 && $blob =~ ^[A-Za-z0-9+/]+=*$ ]] ||
        fail "The recovery SSH host key is not ECDSA P-384."
    printf '%s %s\n' "$algorithm" "$blob"
}

# All receiver modes run in a private mount namespace. Use a private path
# under /run, not the recovery OS's configured mount point.
recovery_identity() (
    local mode=$1 scratch mounted=0 stage='' key pubkey algorithm blob
    check_identity_partition
    identity_filesystem || fail "$identity_device does not contain the expected recovery SSH filesystem."
    scratch=$(mktemp -d /run/i4-recovery-ssh.XXXXXXXX) || fail "Could not stage the recovery SSH mount."
    trap '[[ -z $stage ]] || rm -rf -- "$stage"; (( ! mounted )) || umount "$scratch"; rmdir "$scratch"' EXIT
    mount -t ext4 -o ro,noload,nosuid,nodev,noexec "$identity_device" "$scratch" ||
        fail "Could not mount $identity_device."
    mounted=1
    key=$scratch/ssh_host_ecdsa_key
    if [[ $mode == rw ]]; then
        [[ ! -L $key.pub && ( ! -e $key.pub || -f $key.pub ) ]] ||
            fail "Unsafe recovery SSH public key path."
        if [[ -e $key || -L $key ]]; then
            pubkey=$(public_from_private "$key") || return 1
            if [[ -f $key.pub ]] && read -r algorithm blob _ < "$key.pub" &&
                [[ "$algorithm $blob" == "$pubkey" ]]; then
                umount "$scratch" || fail "Could not unmount $identity_device."
                mounted=0
                printf '%s\n' "$pubkey"
                return
            fi
        fi
        umount "$scratch" || fail "Could not unmount $identity_device."
        mounted=0
        mount -t ext4 -o rw,nosuid,nodev,noexec "$identity_device" "$scratch" ||
            fail "Could not mount $identity_device writable for key provisioning."
        mounted=1
        chmod 0700 "$scratch" || fail "Could not secure the recovery SSH filesystem root."
        umask 077
        stage=$(mktemp -d "$scratch/.host-key.XXXXXXXX") || fail "Could not stage the recovery host key."
        if [[ ! -e $key && ! -L $key ]]; then
            ssh-keygen -qt ecdsa -b 384 -N '' -C bc250-recovery -f "$stage/key" &&
                ln -- "$stage/key" "$key" || fail "Could not install the recovery SSH private key."
        fi
        pubkey=$(public_from_private "$key") || return 1
        # The private key is authoritative. Recreate a missing or stale .pub.
        printf '%s\n' "$pubkey" > "$stage/public" &&
            chmod 0644 "$stage/public" &&
            mv -T -- "$stage/public" "$key.pub" || fail "Could not install the recovery SSH public key."
        rm -rf -- "$stage" || fail "Could not clean up the recovery SSH key staging directory."
        stage=''
        sync -f "$scratch" || fail "Could not sync the recovery SSH filesystem."
    else
        pubkey=$(public_from_private "$key") || return 1
    fi
    umount "$scratch" || fail "Could not unmount $identity_device."
    mounted=0
    printf '%s\n' "$pubkey"
)

identity_hash() {
    local hash
    hash=$(printf '%s' "$1" | sha256sum) || return
    printf '%s\n' "${hash%% *}"
}

warn_identity_pin() {
    printf 'WARNING: The BC250 recovery SSH host key is not pinned in this configuration.\nSet bc250.recovery-ssh.host-public-key in constants.nix to the following public key, then rerun recovery deployment:\n%s\n' "$1" >&2
}

prepare_identity() {
    local expected=$1 pubkey
    [[ $EUID == 0 && $expected =~ ^[0-9a-f]{64}$ ]] || fail "Expected root and the configured host key hash."
    exec 9>>"$lock"
    flock -n 9 || fail "Another recovery deployment is running."
    check_devices
    ensure_identity_partition
    pubkey=$(recovery_identity rw)
    if [[ $(identity_hash "$pubkey") != "$expected" ]]; then
        warn_identity_pin "$pubkey"
        fail "Recovery ISO left unchanged."
    fi
}

matches_recovery_identity() {
    local pubkey hash
    pubkey=$(recovery_identity ro) || return 1
    hash=$(identity_hash "$pubkey") || return 1
    if ! grep -Eq "^options .*[[:space:]]i4\\.bc250-recovery-ssh=$hash([[:space:]]|$)" "$1"; then
        warn_identity_pin "$pubkey"
        return 1
    fi
}

parse_boot_entry() {
    local grub=$1 id=$2 kernel placeholder options initrd extra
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
    BOOT_KERNEL=$kernel
    BOOT_INITRD=$initrd
    BOOT_ENTRY=$(printf 'title NixOS emergency recovery\nlinux /nixos-recovery/%s/vmlinuz\ninitrd /nixos-recovery/%s/initrd\noptions %s\n' \
        "$id" "$id" "$options")
}

extract_boot() {
    local iso=$1 dest=$2 id=$3 grub
    grub=$(bsdtar -xOf "$iso" EFI/BOOT/grub.cfg)
    parse_boot_entry "$grub" "$id"
    bsdtar -xOf "$iso" "$BOOT_KERNEL" > "$dest/vmlinuz"
    bsdtar -xOf "$iso" "$BOOT_INITRD" > "$dest/initrd"
    [[ -s $dest/vmlinuz && -s $dest/initrd ]] || fail "Missing kernel or initrd in the ISO."
    printf '%s\n' "$BOOT_ENTRY"
}

check_partition() {
    [[ -b $device ]] &&
        read_lsblk "$device" PARTUUID,PARTLABEL,MOUNTPOINTS,RO &&
        [[ $LSBLK_PARTUUID == "$partuuid" &&
           $LSBLK_PARTLABEL == 'NixOS recovery' &&
           $(blockdev --getsize64 "$device") == 4294967296 ]] ||
        fail "The expected 4 GiB NixOS recovery partition is not at $device."
    [[ $LSBLK_RO == 0 && -z $LSBLK_MOUNTPOINTS ]] &&
        ! compgen -G "/sys/class/block/${device##*/}/holders/*" >/dev/null ||
        fail "The recovery partition is mounted, in use, or read-only."
    read_blkid "$device" &&
        [[ $BLKID_LABEL == "$label" && $BLKID_TYPE == iso9660 ]] ||
        fail "$device does not contain the expected NixOS recovery filesystem."
}

check_esp() {
    local esp_device
    esp_device=$(findmnt -rn -o SOURCE --mountpoint "$esp")
    [[ $esp_device == "${disk}p1" &&
       $(lsblk -dnro PARTUUID "$esp_device") == "$esp_uuid" ]] ||
        fail "The expected EFI partition is not at $esp."
}

check_devices() {
    check_partition
    check_esp
    [[ -f $esp/loader/entries/$entry ]] || fail "The existing recovery boot entry is missing."
}

# Status mounts the ISO, its store, and the host key filesystem read-only.
read_status() {
    local config="$esp/loader/entries/$entry" boot=mismatch kernel initrd options system etc keys iso_kernel iso_initrd
    exec 9>>"$lock"
    flock -sn 9 || fail "A recovery deployment is running."
    check_partition
    check_esp
    scratch=$(mktemp -d)
    cleanup_status() {
        umount "$scratch/store" 2>/dev/null || :
        umount "$scratch/iso" 2>/dev/null || :
        rm -f -- "$scratch/entry"
        rmdir "$scratch"/{store,iso} "$scratch" 2>/dev/null || :
    }
    trap cleanup_status EXIT
    mkdir "$scratch/iso" "$scratch/store"
    mount -t iso9660 -o ro,nosuid,nodev,noexec "$device" "$scratch/iso"
    mount -t squashfs -o loop,ro,nosuid,nodev,noexec "$scratch/iso/nix-store.squashfs" "$scratch/store"
    [[ -f $scratch/iso/EFI/BOOT/grub.cfg && ! -L $scratch/iso/EFI/BOOT/grub.cfg ]] ||
        fail "Missing GRUB configuration in the recovery ISO."
    parse_boot_entry "$(<"$scratch/iso/EFI/BOOT/grub.cfg")" check
    iso_kernel="$scratch/iso/$BOOT_KERNEL"
    iso_initrd="$scratch/iso/$BOOT_INITRD"
    [[ -f $iso_kernel && ! -L $iso_kernel && -s $iso_kernel &&
       -f $iso_initrd && ! -L $iso_initrd && -s $iso_initrd ]] ||
        fail "Missing kernel or initrd in the recovery ISO."
    printf '%s\n' "$BOOT_ENTRY" > "$scratch/entry"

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
            cmp -s "$iso_kernel" "$esp$kernel" &&
            cmp -s "$iso_initrd" "$esp$initrd"; then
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
    read_blkid "$iso_dir/recovery.iso" &&
        [[ $BLKID_LABEL == "$label" && $BLKID_TYPE == iso9660 ]] ||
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
elif [[ $0 == prepare-recovery-bc250 ]]; then
    prepare_identity "$@"
elif [[ $0 == deploy-recovery-bc250 ]]; then
    main "$@"
elif [[ ${BASH_SOURCE[0]:-} == "$0" ]]; then
    fail "Run ./utils/deploy-all.py recovery instead."
fi
