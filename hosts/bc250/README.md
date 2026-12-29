# BC250 — CachyOS gaming PC

This is the live CachyOS setup for `ilma4@bc250`, not a flake output. Deploy
from the repository with:

```sh
./utils/deploy-all.py bc250.config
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
  policy. AI package review is [opt-in](sources/codex/README.md) for both yay and
  pacman. Mirrorlists, keyrings and `.pacnew` files stay with pacman. The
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

## systemd memory

On CachyOS with systemd 262.2-1, Sway idle and Steam stopped, about
80 minutes after boot, the eight systemd processes used **34.8 MiB PSS**
including **16.7 MiB anonymous**. Summing RSS gave 89.1 MiB because it
counts shared mappings repeatedly. Median KiB over nine samples 250 ms
apart from `/proc/PID/smaps_rollup`:

| Process | PSS | Pss_Anon |
| --- | ---: | ---: |
| PID 1 | 7,264 | 4,996 |
| udevd | 7,073 | 4,256 |
| journald | 6,318 | 1,304 |
| User manager | 4,905 | 2,696 |
| networkd | 4,043 | 1,304 |
| resolved | 2,652 | 912 |
| logind | 2,132 | 984 |
| timesyncd | 1,279 | 672 |
| Total | 35,666 | 17,124 |

Most of the rest was file-backed and potentially reclaimable, including
4.9 MiB for journald. The 50 MiB journal limit applies to disk usage in
`/var/log/journal`, not reserved RAM. Keep the network services: networkd
configures enp4s0 and `/etc/resolv.conf` points to the resolved stub.
Replacing both could save at most their 2.2 MiB of anonymous memory
before accounting for the replacement's own anonymous memory.

Fresh udevd instances in private mount, network and PID namespaces with
an empty `/run` used 2,356 KiB anonymous versus 2,156 KiB with only
`40-usb_modeswitch.rules` masked (medians of three starts each). Keep
USB mode switching for that small difference. Disabling glibc's tcache
and lowering the trim threshold to 32 KiB saved only about 36 KiB after
three rule reloads. These tests didn't replay boot device events.

### Returning unused udevd heap pages after boot

Most of the difference between fresh and live udevd was unused heap
space, not live device state. About 80 minutes after boot, the live
daemon's 2,924 KiB glibc heap contained about 1,770 KiB in free chunks.
The exact events that grew the heap weren't traced. BC250 boots with
`psi=0`, so udevd can't rely on PSI notifications to trigger trimming.

The enabled [bc250-udevd-trim.timer](system/etc/systemd/system/bc250-udevd-trim.timer)
fires once about two minutes after boot. Its [oneshot service](system/etc/systemd/system/bc250-udevd-trim.service)
waits up to 30 seconds for the udev queue to drain before requesting a
trim. A timeout fails the service without sending the signal. Deployment
doesn't start the timer; it takes effect next boot. Check the result with
`journalctl -b -u bc250-udevd-trim.service`.

On systemd 262.2-1, with the queue idle, this one-off request returned
unused pages without restarting udevd or reloading its rules:

```sh
sudo systemctl kill --kill-whom=main --kill-value=0x300 -s RTMIN+18 systemd-udevd.service
sudo udevadm control --ping
```

This is a [systemd control signal](https://github.com/systemd/systemd/blob/v262.2/src/shared/common-signal.h),
not a generic way to trim arbitrary processes. The [udevd handler registration](https://github.com/systemd/systemd/blob/v262.2/src/udev/udev-manager.c#L1409)
selects the default trim operation, which releases unused hashmap pools
and calls `malloc_trim(0)`. Verify handler support before using elsewhere.

| KiB, same PID 406 | Before | After ping |
| --- | ---: | ---: |
| Anonymous PSS | 4,256 | 2,884 |
| Resident heap | 2,828 | 1,456 |
| Anonymous huge pages | 2,048 | 0 |

The **1,372 KiB** reduction was entirely in the heap. The huge page
split; its full size isn't an additional saving. About 530 KiB remained
above a fresh daemon. Future device events can reuse heap space, so
this is a point-in-time measurement, not a guaranteed saving per boot.

### ModemManager and udev memory

BC250 doesn't use cellular networking. We removed `modemmanager` with
`sudo pacman -R modemmanager` and kept `usb_modeswitch` explicitly installed.
This is a manual package choice, not enforced by deploy. Reinstall
`modemmanager` if NetworkManager needs cellular support.

Even with ModemManager inactive, `systemd-udevd` loaded its 27 rules.
In isolated fresh starts on BC250 with systemd 262.2, omitting those rules
while keeping USB mode switching saved about 604 KiB of anonymous memory
(`Pss_Anon` in `/proc/PID/smaps_rollup`). Reloading the live daemon after
removal didn't reduce its footprint: it remained at about 4 MiB.

## Ananicy memory

After about an hour, `ananicy-cpp 1.2.0-1.1` with
`cachyos-ananicy-rules 1:1.1.50-1` reported 15,818 rules. The live
daemon's `/proc/PID/smaps_rollup` showed 9,636 KiB anonymous, about
2,475 KiB file-backed PSS, 16,956 KiB RSS and no swap. Separately,
the 12 perf event mappings totalled 3,120 KiB (zero reported RSS),
and the BPF maps reported about 907 KiB of memlock in `/proc/PID/fdinfo`.
Don't count these kernel allocations as savings from trimming rules.
The memory cgroup controller is disabled, so the unit's MemoryHigh and
MemoryMax don't enforce limits here.

Compared five fresh starts per variant in Bubblewrap with private PID,
IPC and network namespaces and a read-only copy of `/etc/ananicy.d`.
A temporary preload hook sampled Pss_Anon at entry to
`bpf_object__load_skeleton` and exited before loading BPF. These are
startup comparisons, not steady-state measurements during a game.

| Rules under 00-default/Games | Anonymous KiB |
| --- | ---: |
| Stock | 9,488–9,492 |
| Filter both game catalogs by local Steam manifests | 2,564 |
| Replace wine_proton and linux-native with just the sekiro.exe rule | 2,400–2,404 |

Filtering saved about **6.8 MiB** while keeping the separate Steam,
Wine, Gamescope and desktop rules. The test kept blank-line-separated
blocks with no Steam store app URL or at least one ID matching a local
appmanifest. Only 26 of 44 manifests matched (some are runtimes).
For example, the filter dropped `sekiro.exe` because there was no local
manifest for app 814380. Calling `malloc_trim(0)` on the full set saved
only 24 KiB.

### Installed game rules

The [live filter](system/usr/local/libexec/bc250-ananicy) instead matches
executable filenames in Steam manifest install directories, `~/Games`
(including Sekiro) and `~/bloodborne/bbport/out`. A filename shared by
several games can retain a rule. Games outside these roots won't be
discovered. It scans as ilma4 and only copies rules from the packaged
catalogs. Two read-only directory mounts in Ananicy's private namespace
replace those catalogs without modifying pacman files. On BC250 this
left 44 catalog rules, 899 total, and **2,500 KiB live Pss_Anon**
(down 6.97 MiB).

The system `bc250-ananicy.service` runs before Ananicy at boot. The
same-named user service starts the system job via existing noninteractive
sudo at user manager startup (login, no lingering) and hourly while
logged in. It skips detected games (Steam IDs, executable names and
paths, Wine and emulators), checks again before publishing changes,
and only restarts a running daemon if the generated rules changed.
To refresh after an install, run `systemctl --user start bc250-ananicy`.
Check `journalctl -u bc250-ananicy` and
`/var/lib/bc250-ananicy/games/installed.rules`. To restore stock rules,
remove the `ananicy-cpp.service.d/installed-games.conf` override,
reload the system manager and restart Ananicy.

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

## Headphone-only audio

WirePlumber is masked for this user; pipewire-pulse is enabled via
`pipewire-pulse.socket` (see
[home/.config/systemd/user/sockets.target.wants/pipewire-pulse.socket](home/.config/systemd/user/sockets.target.wants/pipewire-pulse.socket)),
so PulseAudio clients work through it. The only route is mono/stereo
playback → Sony WH-1000XM5 EQ → KT USB Audio (48 kHz stereo). Use native
PipeWire, ALSA through PipeWire, or PulseAudio through pipewire-pulse.
Select stereo in games; there's no surround downmix, microphone, HDMI
fallback or Bluetooth audio.

- [kt-headphones.path](home/.config/systemd/user/kt-headphones.path) watches
  the adapter's stable ALSA by-id link. [kt-headphones](home/.local/bin/kt-headphones)
  resolves its current card number, restores the hardware mixer and builds
  [kt-route.c](home/.config/pipewire/kt-route.c) into `$XDG_RUNTIME_DIR` on
  first use or source change. Requires cc, pkg-config, libpipewire headers,
  amixer and flock. If replacing the DAC, update the path in both files.
- The router owns the ALSA sink and links. It connects existing and new
  streams, duplicates mono to both channels and uses passive EQ output links
  so the DAC closes when idle. Removing the USB link stops the router.
- Sway's volume and mute keys adjust the DAC's Headphone mixer directly,
  one hardware step per press. The initial setting is 11/100 (−44.5 dB);
  subsequent settings persist in `~/.local/state/kt-headphones`.

After deployment, reboot or start a fresh user session. To check routing
while playing audio:

```sh
systemctl --user status kt-headphones.path kt-headphones.service pipewire-pulse.socket
pactl info
pw-link -l
```

Look for application outputs linked to `sony_wh1000xm5_eq`, and
`sony_wh1000xm5_eq_output` linked to `kt_headphones`. The service should
be inactive without the DAC. The old WirePlumber tuning drop-ins are inert
while masked. To roll back, restore the previous checkout and redeploy,
then remove the new user mask, path enablement link and
`~/.config/pipewire/client.conf.d/90-headphones.conf` on the host
(deploy does not prune files) before rebooting.

## Application launcher

Before deploying the Sway config, install `ttf-jetbrains-mono` with pacman
and `aur/tofi` with yay. Reload Sway after deployment. `Mod+Space` (as on
msi-modern) and `Mod+D` open Tofi's desktop app launcher. Use
`Mod+Ctrl+Space` to switch focus between floating and tiled windows.

## Suspend policy

Sway requests suspend after 10 minutes of session inactivity, respecting
Wayland idle inhibitors and systemd sleep inhibitors. Install `swayidle` on
BC250 (`sudo pacman -S --needed swayidle`) and start a new Sway session after
deploying. Controller input alone may not reset Sway's idle timer; for games
that don't inhibit idle themselves, use `systemd-inhibit --what=sleep` to wrap
the game command.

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

The BC250 job builds [patched wlroots, Gamescope and a private Wine driver](SWAY-MEMORY.md)
as `ilma4` using makepkg. Install base-devel first. Missing build dependencies
are installed with pacman; source downloads require network access. The
receiver installs the finished packages together, replacing only stock
wlroots and Gamescope before deploying the home files. It rebuilds only when a package
is missing, its installed version changes, or its PKGBUILD or patch changes.
The next tty1 login enables shared blending and FSR 1; deployment doesn't restart Sway.
Sekiro uses Wine's native Wayland driver, without Xwayland or Gamescope.
On matching Wine versions the launcher mounts the solid-window driver
only for Sekiro. Run `SEKIRO_SOLID_WINDOW=0 sekiro.sh` to use stock Wine.
Set the game to fullscreen 2560×1440 on the 4K output for Sway FSR.
The launcher uses flock and leaves the desktop scale unchanged.

Package changes aren't included in file backups. To revert, run
`sudo pacman -R winewayland-solid-window` and
`sudo pacman -S wlroots0.20 gamescope` and restart Sway. Revert the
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

## Q36 Muse Glimmer 1.5 inference

The system unit [`q36-muse.service`](system/etc/systemd/system/q36-muse.service)
starts a [q36](https://github.com/Ninnix/q36) Vulkan inference server as the
dedicated system user `q36`. Only `q36-muse.socket` starts at boot; the
model stays unloaded until the first request. Deployment installs the socket's
`sockets.target.wants` link and removes the old service enablement link.
To start listening before the next reboot, run
`sudo systemctl start q36-muse.socket`. To preload the model, run
`sudo systemctl start q36-muse.service` (this also starts the socket).
After 15 minutes without active client connections, q36 saves eligible KV
cache state and exits, releasing model and Vulkan memory. The socket stays
open and the next request starts q36 again, so allow for model load time.
Run `sudo systemctl stop q36-muse.socket` to stop both units and prevent
further activation. If the old service was running during deployment, stop
it before starting the new socket for the first time.
The upstream source is not vendored in this repo: it is pinned to commit
`a18f173842c6f807b3256ddc313ffebba5e69617` in `receive.py`, which downloads
the SHA-256-verified GitHub tarball from `https://github.com/Ninnix/q36`
onto bc250 whenever a rebuild is pending, applies
[`socket-idle.patch`](sources/q36/socket-idle.patch), then builds
`make -B q36-server VULKAN_CFLAGS=-DQ36_VULKAN_REQUIRE_BC250` as `ilma4`
when the pinned revision, patch, build flags, or installed artifacts differ, and installs
the binary and compiled `vulkan/*.spv` shaders to `/usr/local/lib/q36/`
(the server loads shaders from its working directory). The build needs
`make`, `patch`, a C compiler, `glslangValidator`, and the Vulkan loader on bc250.

Deployment downloads the recommended pair from `download_model.sh` into
`/var/lib/q36/models/`, verifying size and SHA-256 before installing:

- `Muse-Glimmer-1.5-30B-UD-IQ3_XXS.gguf` (unsloth, 12,124,419,872 bytes)
- `Muse-Glimmer-1.5-30B-DFlash2-Q2-600M.gguf` (Ninnix96, 596,810,112 bytes)

The server starts with a 16k context, `--prefill-chunk 256`, KV cache
`-ctk q8_0 -ctv q4_0`, DFlash2 speculative decoding (`--mtp-draft 4
--mtp-margin 0`), and a disk KV cache under `/var/lib/q36/kv`
(`--kv-disk-space-mb 8192`), binding `192.168.1.101:8000`. It has no
authentication; keep the bind address on the LAN. Deployment provisions the
build, models, and user without starting the listener or loading the model. To check
it from another host:

```sh
curl http://192.168.1.101:8000/v1/models
curl http://192.168.1.101:8000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model": "Muse-Glimmer-1.5-30B", "messages": [{"role": "user", "content": "Hello"}]}'
```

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
