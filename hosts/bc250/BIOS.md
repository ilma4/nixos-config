# BC250 BIOS via systemd-boot

The [staging script](stage-bios.sh) creates a **stock** entry for
[TuxThePenguin0's P3.00 CHIPSETMENU](https://gitlab.com/TuxThePenguin0/bc250-bios/-/blob/main/BC250_3.00_CHIPSETMENU.ROM)
and optionally a **custom** entry. Here “stock” means our known baseline,
**not** factory firmware or a backup of this board. Both entries require a
local keyboard confirmation. Neither changes the boot default.

## Before starting

- Have a display, keyboard, stable power and a tested SPI recovery method.
  Disable any external automatic power cycling. Neither the stock entry nor
  the recovery OS can help if the firmware no longer reaches systemd-boot.
- Save BIOS settings and a verified full dump **off the machine**. For
  example, if flashrom supports the internal programmer on this board:

  ```sh
  sudo flashrom -p internal -r before-1.rom
  sudo flashrom -p internal -r before-2.rom
  cmp before-1.rom before-2.rom
  stat -c %s before-1.rom  # expect 16777216
  ```

  Stop on any error, ambiguity or mismatch. See the [BC250 flashing
  guide](https://elektricm.github.io/amd-bc250-docs/bios/flashing/) for
  programmer recovery and CMOS clearing.
- Check `bootctl status`: systemd-boot, ESP mounted at `/boot`, Secure Boot
  off (unsigned EFI tools). Check `df -h /boot` for space (~18 MiB per entry
  plus room for kernel updates). Record the normal guarded default.

## Prepare on CachyOS

Work in a private directory outside the checkout with a copy of
`hosts/bc250/stage-bios.sh`. Download as an ordinary user:

```sh
curl -fL 'https://raw.githubusercontent.com/kenavru/BC-250/main/4U12G%20BIOS%20Update.zip' -o kit.zip
curl -fL 'https://github.com/pbatard/UEFI-Shell/releases/download/26H2/shellx64.efi' -o shell.efi
curl -fL 'https://gitlab.com/TuxThePenguin0/bc250-bios/-/raw/main/BC250_3.00_CHIPSETMENU.ROM' -o stock.rom
```

### Reproduce the S3 AP-order trial image offline

The [builder](sources/sleep/build-s3-rom.py) is specific to the
CHIPSETMENU distribution image, **not** to a live SPI backup. From
a private directory, use Python 3.12+, GCC and GNU binutils, with
`bc250` set to the absolute path of this checkout's `hosts/bc250`:

```sh
curl -fL 'https://codeload.github.com/LongSoft/UEFITool/tar.gz/refs/tags/0.28.0' -o uefitool028.tar.gz
python3 "$bc250/sources/sleep/build-s3-rom.py" stock.rom uefitool028.tar.gz candidate.rom
echo 'eae1c598723a93127ade95ef4460b7039579a022c70ce1ca28af741a08a06b32  candidate.rom' | sha256sum -c -
```

The builder pins its inputs, requires bit-exact recompression of
the original LZMA stream and writes a new file only. It never
accesses hardware. The independent engineering review applies to
that exact digest only. This file does not include board-specific
settings. See the [trial notes](S3.md#offline-ap-order-candidate)
and recovery requirements above. Do not write a distribution image
over the complete live chip.

### Stage the EFI tools

Choose **one** command. The output directory must not exist. For custom
firmware supply the trusted lowercase SHA-256 of a reviewed, board-compatible
16 MiB raw ROM. Size and digest alone do not prove compatibility.

```sh
# Stock only
bash stage-bios.sh staged kit.zip shell.efi stock.rom

# OR both
bash stage-bios.sh staged kit.zip shell.efi stock.rom custom.rom YOUR_CUSTOM_SHA256
```

The script pins the stock ROM, EDK II shell and extracted AFU by SHA-256.
It ignores the kit's P5.00 ROM. Unlike the bundled Flash.nsh, it omits
`/x` to retain the ROM ID check. **Do not force a rejected image.**

Only after successful staging, inspect the files and install from your own
trusted directory:

```sh
cat staged/loader/entries/*.conf staged/EFI/bc250-bios/*/*.nsh
sudo bash stage-bios.sh --install staged
```

Installation checks the same ESP PARTUUID as `bc250-boot-rearm` and verifies
the copied files. Confirm the guarded default is unchanged in the listing.
If anything fails, stop and clean up before retrying.

## Flash at the console

1. Reboot and hold **Space** to open systemd-boot. Select **BC250 BIOS
   flash: stock** or **custom** once. Do not set it as the default.
2. Let the shell run its adjacent `startup.nsh`. Check the displayed target,
   digest and prompt directory (`FS…:\EFI\bc250-bios\stock` or `custom`).
   The displayed digest is a label, not a fresh verification. If anything
   differs or the startup script didn't run, type `exit` before flashing.
3. Type **`flash-stock.nsh`** or **`flash-custom.nsh`** and press Enter.
   This starts AFU, including boot block programming. **Do not interrupt
   power.** The script requests a cold reboot only on AFU status zero.
   If AFU stalls or reports failure, leave power on, photograph the output
   and assess recovery before resetting. Never retry blindly.
4. After successful programming and reset, follow the guide's CMOS clear
   procedure with power disconnected. Restore boot order and settings.
   Check `cat /sys/class/dmi/id/bios_version`, the chipset menu and
   `bootctl status`. Version alone cannot distinguish P3.00 mods.
   Recheck [S3](S3.md): the sleep helper assumes P3.00 setup offsets.

## Remove or replace

Remove unused EFI tools after testing. To replace a ROM, remove both
entries and stage a fresh directory. This does not undo a flash.

```sh
sudo rm -f /boot/loader/entries/00-bc250-bios-stock.conf /boot/loader/entries/00-bc250-bios-custom.conf
sudo rm -rf /boot/EFI/bc250-bios
sudo sync -f /boot
```
