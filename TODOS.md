# Fix for gamescope on bc250

https://github.com/ValveSoftware/gamescope/issues/2253

# more stuff into deploy-all.py

- zed extensions (not covered by config)
- zed language serveres / formanters

- pi extensions
- maybe some configs

# Secure boot on msi-modern

- secure boot
- decrypt root volume with tmp2

# extract.nix

Make configs for programs available without nix (i.e. tmux config and so on).
Make github runner to "extract" them.

# Persistent SSH tmux sessions

SSH-scoped tmux servers can disappear after a NixOS switch, causing the auto-attach fallback to create a new server. Run tmux as a persistent systemd user service with user lingering and use `tmux new-session -A -s default`.

# Setup ntfy server to send notification

# Can I bike to the office without rain?

use openweather prescription map to check if I can go to the office without rain

# Monitorings and alerts

- check status of podman containers
  - or even status of selected systemd services
- check availability of services (i.e. curl of `myservice.ilma4.home.arpa` returns 200)
- check S.M.A.R.T. of disks
- check available disk space
- check free RAM
- check CPU load
- check status of restic backups
- alerts
- collect data from multiple machines
- lightveight (can run on cheap VPS)
- simple configuration (preferrably declarative)

- wire backups to prometheus
  - get report if snapshot size increased more than 10%
    - launch codex to investigate
- server disk spaces
- smart of disks

- reachibility of my self-hosted services

- telegram notifications if someting fails

# Constants!

Define more constants to simplify secrets/path/locations etc. management

- Use constants to update the password on the restic repositories
  - activation script, that checks if the current password is working, otherwise do not apply the update
  - similar thing can be used for other "statefull services"

# Configs for msi-moder Ubuntu

## Autoinstall config

- autoinstall like in ubuntu-vm
- make it work with Ventoy
- how to add secrets here?

## Script to setup everything on ubuntu itself

- swap
- zswap
- libvirt + qemu-kvm
- packages
  - ???
- allow to use it as nix builder
- wakeup-on-lan and autosleep

# Better neovim config

- make `neovim` to run simple neovim with minimal config

- make `nvim-ide` to run with heavy config

- theme, both light and dark and autoswitch
- tabs
- search files by name
- search text in files
- comments
- folding
