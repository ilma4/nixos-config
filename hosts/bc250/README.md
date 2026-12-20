# BC250 — CachyOS gaming PC

This is the live CachyOS setup for `ilma4@bc250`, not a flake output. Deploy
from the repository with:

```sh
./utils/deploy-all.py bc250
```

The usual clean Jujutsu revision requirement applies (or use
`bc250 --revision REVSET`). BC250 is also in the default and `hosts` plans.
`status --refresh` compares the installed files, modes, links, built
helpers and graphics packages with the selected checkout and checks whether the TT governor is
running. The explicit BC250 command doesn't need
Nix on either end, doesn't push, and doesn't install a deployment daemon.

For manual firmware updates, see [BC250 BIOS flashing](BIOS.md).
Normal deployment does not stage or flash firmware.

## What is managed

- [`system/`](system/) maps to `/`. This includes the live
  [pacman.conf](system/etc/pacman.conf) with `bc250-cachyos` ahead of the stock
  repositories, its three hooks and their helpers, and the package-review
  policy. Mirrorlists, keyrings and `.pacnew` files stay with pacman. The
  existing custom repo uses `SigLevel = Optional TrustAll`; packages from
  that repo are not required to have a trusted signature.
- The low-RAM and hardware setup is in the kernel command line, boot/initramfs
  inputs, swap and zram settings, sysctl, module settings, udev rules and
  thinkfan configuration. There was no `/etc/sysfs.conf` on this machine;
  runtime files under `/sys` are not copied. The snapshot retains
  `cgroup_disable=memory`, `psi=0`, zswap and `mitigations=off` as found;
  the last setting disables CPU vulnerability mitigations.
- [`system/etc/systemd/system/`](system/etc/systemd/system/) includes local
  units, overrides, enablement links, and masks. Units
  that were disabled (including CPU unlock and the memory audit timer) were
  saved without enabling them. The TT GPU governor is enabled at boot via
  `default.target.wants/cyan-skillfish-governor.service`, the unit provided by
  the installed `cyan-skillfish-governor-tt` package. Its local override
  conflicts with the SMU governor; do not enable both.
- [`home/`](home/) maps to `/home/ilma4`: Sway, Steam autostart, the bar and
  monitor profile, Fish login, foot, audio settings, user units, local
  game launchers and utility scripts, and yay review integration. The
  Codex launcher symlink stays with its installer. The monitor profile is
  unpacked from the [shared XZ archive](../msi-modern/Dell_U2725QE_DisplayP3_v2.icm.xz) by the
  deployment script, not duplicated in `home/`. SSH keys and Codex
  credentials are not included.
- Dropbear serves SSH on port 22 with public-key authentication and no
  root login. Keep OpenSSH installed for SFTP and fallback, but disable
  `sshd.service` (deploy doesn't prune its enablement link). The boot guard
  checks for Dropbear listening on port 22.
- [`sources/`](sources/) includes the two local Rust helpers. Deploy builds
  them when the source, build settings, or installed artifact differs,
  including on the first deploy to establish a build stamp. Before compiling,
  [the receiver](receive.py) runs `/usr/bin/rustup` as `ilma4` to install
  the pinned, minimal toolchain into `~/.local/state/bc250-deploy/rustup/`
  if needed. It compiles as `ilma4` without changing the login user's
  default toolchain, then installs the built helpers as root.

## SSH provisioning and memory comparison

Before deploying the Dropbear units on a fresh installation, install
`dropbear` and convert the existing CachyOS keys locally as root:

```sh
dropbearconvert openssh dropbear /etc/ssh/ssh_host_ecdsa_key /etc/dropbear/dropbear_ecdsa_host_key
dropbearconvert openssh dropbear /etc/ssh/ssh_host_rsa_key /etc/dropbear/dropbear_rsa_host_key
```

Keep the converted keys root-only (0600) and repeat conversion after key
rotation. Dropbear doesn't offer the hybrid ML-DSA/Ed25519 key. The recovery
P-384 key stays separate, and `sshdgenkeys.service` remains masked to avoid
regenerating the retired Ed25519 key. Test a new login before disabling
OpenSSH. If reverting, restore both boot-rearm files as well.

With Steam stopped, two test listeners ran side by side on BC250. Median
PSS in KiB over nine samples 250 ms apart, summed from
`/proc/PID/smaps_rollup` for the listener and SSH workers only:

| State | OpenSSH 10.6p2 | Dropbear 2026.95 | Saved |
| --- | ---: | ---: | ---: |
| Idle | 2,125 | 764 | 1,361 |
| One session running `sleep` | 6,910 | 1,230 | 5,680 |

PSS apportions shared pages, including those shared with the production
OpenSSH daemon still running during the test. These are process footprint
estimates, not changes in whole-system free memory.

## WirePlumber memory use

BC250 uses HDMI stereo and USB audio. Two user drop-ins reduce the memory
WirePlumber spends probing unused devices and codecs:

- [90-no-a52.conf](home/.config/systemd/user/wireplumber.service.d/90-no-a52.conf)
  masks the ALSA A52 encoder configuration with `/dev/null` only inside
  WirePlumber's mount namespace. This avoids loading FFmpeg during profile
  probing. WirePlumber loses software AC-3 surround encoding, but other
  applications still see the system ALSA configuration.
- [90-bc250.conf](home/.config/wireplumber/wireplumber.conf.d/90-bc250.conf)
  disables Bluetooth audio and camera discovery in the main profile. It
  leaves ALSA hotplug enabled and does not disable Bluetooth gamepads.

Before tuning, idle WirePlumber used 26.5 MiB PSS. Libraries loaded by the
A52 probe accounted for 11.4 MiB of that footprint. Disabling Bluetooth
and camera monitoring saved another 3 MiB PSS in an isolated test with
ALSA monitoring off. These are not measured whole-system savings.

After deployment, log out and back in or run the following as `ilma4` on
BC250 when a brief audio interruption is acceptable:

```sh
systemctl --user daemon-reload
systemctl --user restart wireplumber.service
wpctl status
pid=$(systemctl --user show -p MainPID --value wireplumber.service)
grep -E '^(Rss|Pss|Pss_Anon):' "/proc/$pid/smaps_rollup"
grep -E 'pcm_a52|libavcodec|bluez5|v4l2|libcamera' "/proc/$pid/maps"
```

Check the HDMI sink and USB audio after reconnecting it. The last command
should print nothing. To restore a feature, remove the corresponding
drop-in or setting from both the checkout and the host, then reload and
restart as above.

## Suspend policy

Normal suspend uses ACPI S3 via the vendored
[bc250-sleep](https://github.com/superkeka/bc250-sleep/tree/9f1b0d2d48b0498d4e3406b0ec409189f09ac78c) 1.2.3.
The regular deploy manages [config](system/etc/bc250-sleep/config) and
the sleep policy. Installation and updates of the kernel modules, suspend
override and S3 table are separate. The corrected six-core BIOS
[resumes without NVMe polling](S3.md#one-boot-test-without-nvme-polling).
When parking threads, restore `nvme.poll_queues=1` in the boot
templates and the CachyOS entries in `/boot/loader/entries/`.
The regular deploy updates the command-line templates, not these entries.

**Check the firmware first.** The host config now assumes the
[P3.00 AP-order correction](S3.md#hardware-trial). On unmodified
six-core P3.00, set `BC250_SPARE_CPUS="8 9 10 11"` instead before
enabling S3. Both builds report P3.00; the version string is not
enough to tell them apart. If reverting, also verify that all CachyOS boot
entries have `nvme.poll_queues=1` before rebooting.

On BC250, from a copy of this directory:

```sh
sudo install -Dm644 system/etc/bc250-sleep/config /etc/bc250-sleep/config
sudo ./bc250-sleep/install.sh
sudo /etc/bc250-sleep/bc250-sleep shutdown default
sudo reboot
# After reboot:
sudo /etc/bc250-sleep/bc250-sleep status
```

The installer rebuilds the initramfs and enables a boot check that sets
CPU DC BTC to 690 mV on BIOS P3.00. If AC power loss resets that setting,
reboot again after the check restores it. Keep the existing `acpi_override`
hook and other SSDTs. With the corrected firmware and `auto`, all
12 threads resume without an unlock. Deployment does not flash the
firmware or enable an unlock. See the [topology comparison](S3.md#six-cores-after-s3).
Avoid hibernating after S3 until reboot.
Normal power-off is unchanged.

See [S3 resume problems and workarounds](S3.md) for the failed and
successful tests, recovery notes, and verification commands.

## Applying and restoring

The BC250 job builds [patched wlroots and Gamescope](SWAY-MEMORY.md)
as `ilma4` using makepkg. Install base-devel first. Missing build dependencies
are installed with pacman; source downloads require network access. The
receiver installs the finished packages together, replacing the stock
providers before deploying the home files. It rebuilds only when a package
is missing, its installed version changes, or its PKGBUILD or patch changes.
The next tty1 login enables shared blending and FSR 1; deployment doesn't restart Sway.
Sekiro runs directly under Sway's Xwayland, not Gamescope. Focus the 4K
display first. The launcher needs jq and flock and temporarily sets the
display scale to 1.5 for all workspaces on that output, restoring it on exit.

Package changes aren't included in file backups. To revert both packages
run `sudo pacman -S wlroots0.20 gamescope` and restart Sway. Revert the
deployment changes as well before deploying again, or it will reinstall
the patched packages.

BC250 needs working SSH, noninteractive sudo, and its existing CachyOS packages
and mirrorlists. Rebuilding the helpers requires the `rustup` package and a
native linker; downloading a toolchain for the first time requires access to
`static.rust-lang.org`.
This is not a bare-metal installer: the mount UUIDs, NIC, swapfile, and
monitor settings are for this machine. The boot-guard units assume the
existing guarded boot entry and initrd. The Codex review hook still expects
the machine's existing Codex login when a review is needed.

Don't deploy while running pacman. The receiver checks the OS, backs up
changed destinations before replacing them, and refreshes the system and
running user systemd managers without starting or restarting services.
The TT governor is the exception: deploy starts it after reloading systemd
only if it isn't already running. On an existing
installation with the obsolete TT unit name, remove its dangling link and old
drop-in once:

```sh
ssh ilma4@bc250 sudo rm -f /etc/systemd/system/default.target.wants/cyan-skillfish-governor-tt.service /etc/systemd/system/cyan-skillfish-governor-tt.service.d/local.conf
ssh ilma4@bc250 sudo systemctl daemon-reload
```

Backups are reported under `/var/lib/i4-deploy/bc250/` and
`~/.local/state/bc250-deploy/`. Each contains previous files or symlinks
plus `paths.json`; a path without a saved copy was newly installed. Restore
selected paths with the appropriate owner (for example `sudo cp -a` for
system files), and reload systemd if restoring units.

Unlisted paths are never pruned. If retiring a managed service, remove its
files and disable it on the machine as appropriate; deleting files from this
repo alone doesn't remove them remotely. Deploy doesn't write to the recovery
partitions, run pacman, rebuild the initramfs, change files under `/boot`, or reboot.
Review boot-related changes before updating the initramfs/boot entries
using the host's normal maintenance workflow. Reload Sway separately if desired.

## Automatic boot recovery

The guarded CachyOS entry gets one attempt. A failed filesystem check or root
mount calls the boot-failure service from the initramfs. The service uses
systemd's forced reboot, which unmounts filesystems even if emergency mode
blocks the normal reboot transaction. After the failed attempt, systemd-boot
selects **NixOS emergency recovery**. A healthy CachyOS boot re-arms the
guarded entry.

Build the initramfs overlay with
`bash hosts/bc250/build-boot-guard.sh /tmp/bc250-boot-guard.cpio`.
When updating the guard, deploy the managed systemd units and replace
`/boot/bc250-boot-guard.cpio` with that archive. The guarded entry loads the
archive after the normal CachyOS initramfs, so kernel updates can rebuild
the normal initramfs independently.

## Root filesystem

CachyOS root uses Btrfs with xxhash64 checksums and `compress=zstd:1`.
Compression applies to new writes, not to extents carried over from ext4.
The existing root UUID was retained.

The in-place conversion kept `/ext2_saved` for offline rollback. It is not
an independent backup. Do not delete it or run a balance while rollback is
still needed. Rolling back discards writes made after conversion; first
back up anything that needs to survive. The corresponding ext4 boot
entries and initramfs images are in `/boot/bc250-ext4-backup/`.
