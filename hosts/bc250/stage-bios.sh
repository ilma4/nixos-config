#!/usr/bin/env bash
set -euo pipefail

die() { echo "$*" >&2; exit 1; }
if [[ $# == 2 && $1 == --install ]]; then
  [[ $EUID == 0 ]] || die "Run --install as root on bc250"
  [[ $(findmnt -nro PARTUUID -M /boot) == 00dd4a68-ef08-42e0-849e-036c2c708ad1 ]] ||
    die "Not the expected BC250 ESP"
  [[ -d /boot/loader/entries && ! -e /boot/EFI/bc250-bios ]] ||
    die "Missing loader entries directory or BIOS files already installed"
  cd -- "$2"
  sha256sum -c SHA256SUMS
  cp -r EFI/bc250-bios /boot/EFI/
  sync -f /boot
  cp loader/entries/00-bc250-bios-*.conf /boot/loader/entries/
  sync -f /boot
  (cd /boot && sha256sum -c -) < SHA256SUMS
  bootctl list --no-pager
  exit 0
fi

[[ $# == 4 || $# == 6 ]] || die "Usage: $0 OUTPUT-DIR UPDATE.zip SHELLX64.efi STOCK.ROM [CUSTOM.ROM SHA256]"
out=$1
kit=$2
shell=$3
stock=$4

verify() {
  local digest
  digest=$(sha256sum < "$1")
  [[ $2 =~ ^[0-9a-f]{64}$ && $digest == "$2  -" ]] || die "SHA-256 mismatch: $1"
}

stage() {
  local name=$1 rom=$2 hash=$3 dir="$out/EFI/bc250-bios/$1"
  mkdir -p "$dir"
  cp -- "$rom" "$dir/bios.rom"
  [[ $(stat -c %s "$dir/bios.rom") == 16777216 ]] || die "Expected a 16 MiB BC250 ROM"
  verify "$dir/bios.rom" "$hash"
  cp -- "$shell" "$dir/shell.efi"
  verify "$dir/shell.efi" 4922d9885ac92d8ab58e5da4eb8ad6cbfbe651ea9cdc03a1ba67355e5ede83b1
  unzip -p "$kit" '4U12G BIOS Update/BIOS EFI/AfuEfix64.efi' > "$dir/AfuEfix64.efi"
  verify "$dir/AfuEfix64.efi" 1f01ee07c5b0160fc0442eae871c054265e009be00a3b71cbed6baee508578f4

  # EDK II searches beside the launched shell first. Never assume fs0: is the ESP.
  printf '%s\r\n' '@echo -off' '%homefilesystem%' "cd \\EFI\\bc250-bios\\$name" \
    "echo BC250 $name SHA256 $hash" \
    "echo Type flash-$name.nsh to WRITE BIOS or exit to cancel." > "$dir/startup.nsh"

  # Flash.nsh from the kit, but keep the ROM ID check and gate reset on success.
  printf '%s\r\n' '@echo -off' \
    '.\AfuEfix64.efi bios.rom /p /b /n /k /rlc:e' \
    'if %lasterror% == 0 then' \
    '  reset -c' \
    'else' \
    '  echo AFU failed. DO NOT power off or reboot. Record the error.' \
    'endif' > "$dir/flash-$name.nsh"

  cat > "$out/loader/entries/00-bc250-bios-$name.conf" <<EOF
title BC250 BIOS flash: $name (${hash:0:12}) - confirmation required
efi /EFI/bc250-bios/$name/shell.efi
EOF
}

mkdir -- "$out"
mkdir -p "$out/loader/entries"
stage stock "$stock" 48fbe5d366e6a56e2fdffdca848426216ba1f083610dab63db89d2f4e6c940b5
if (( $# == 6 )); then
  stage custom "$5" "$6"
fi
(cd "$out" && sha256sum EFI/bc250-bios/*/* loader/entries/*.conf > SHA256SUMS)
