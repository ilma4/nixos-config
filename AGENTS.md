# Project: nixos-config

## Project Description

Configs for nixos, home-manager and nix-darwin for my devices. All configurations use flakes

## Tech Stack

- NixOS
- Nix-Darwin
- Home-Manager
- sops-nix
- podman

## Code Conventions

- Write `set -euo pipefail` at the beginning of every bash script
- Before using an option or package, verify it against the target host in this checkout and its locked inputs.
  - Use [nixos-option](.agents/skills/nixos-option/SKILL.md) to inspect NixOS and embedded Home Manager options, defaults, and definitions.
  - Use [nix eval](.agents/skills/nix-eval/SKILL.md) for host package versions, nix-darwin options, and machine-readable values.

## Project Structure

- `flake.nix` - file describing flake
- `constants.nix` - file with global constants
- `hosts/` - device-specific configurations
  - `hosts/quicksilver/` - macbook from jetbrains, used both as personal and work device. Runs on macOS with nix-darwin. - /nas - ugreen nassync: NAS device used as homelab. Runs on NixOS
    - `quicksilver.nix`
    - `malakhov-home.nix`
  - `hosts/nas/` - my home nas, also used as homelab. Runs on NixOS
    - `nas.nix`
    - `home.nix`
    - `nas.nix`
    - `samba.nix` - configuration for samba
    - `hdd-idle-guard.nix` - spins down hard drives after a period of inactivity
    - `docker-services/` - directory containing nix modules with docker-compose services
  - `hosts/msi-modern/` - personal laptop running on NixOS

  - usually filename ending with `home.nix` is home-manager configuration
  - usually filename ending with `configuration.nix` is main NixOS/Nix-darwin configuration file
  - other .nix file are usually modules specific to the host

- `darwin-modules/` - nix-darwin modules
  - `launchd-agents.nix` - defines launchd agents
- `home/` - home-manager modules
  - `base.nix` - common configuration for all hosts
  - `fonts.nix` - configuration for fonts
  - `dev.nix` - configuration for development tools
  - `raycast.nix` - configures raycast commands (MacOS only)
- `modules/` - nixos modules
  - `base.nix` - common configuration for all hosts
  - `avahi.nix` - enables avahi-daemon
  - `docker-compose.nix` - allows running services using docker-compose. Provides `dockerCompose` option to define services using docker-compose
  - `home-manager.nix` - configuration for home-manager as nixos module
  - `universall-apps.nix` - provides `i4.apps` option, allows install apps on NixOS, home-manager and MacOS with nix-darwin or homebrew
  - `apps.nix` - installs apps on NixOS, home-manager and MacOS using `i4.apps` from universal-apps.nix
  - `zram.nix` - configures zram
  - `nix-settings.nix` - configures nix settings
  - `work.nix` - settings specific to work machine
  - `server.nix` - settings specific to server machines
  - `backup/backup.nix` - configure local restic backups and copy snapshots to remote repositories
- `dotfiles/` - dotfiles for programs. Usually deployed with home-manager
- `secrets/` - secrets encrypted with sops-nix

## Important Notes

- Home-Manager is used as NixOS or Nix-Darwin module where applicable
- DO NOT switch to new configuration unless specifically asked to
- When writing docker container tags, ensure that they exist
- When adding packages from nixpkgs, ensure that they exist
- If you want to introduce a constant, which is usefull in other nix module, define it in `constants.nix`
- When working with secrets, check that they exists
  - If it is not exists, write a script `create-secrets.sh` which adds it. Use `./scripts/sops/i4-sops-sudo set ...`
  - If you remove secrets use `./scripts/sops/i4-sops-sudo unset ...`
- use `jj` jujutsu instead of git when working in this repo

## Environment Setup

- `./utils/flake-check.sh` - to check that the configuration is correct
- `nix-rebuild` - to switch to the new configuration
- `i4-update-host <flake-location>#<configuration> [targetHost]` - to switch a remote NixOS host to the selected flake configuration
  - examples: `i4-update-host .#nas`, `i4-update-host .#<configuration> [targetHost]`
  - `configuration` is the flake output name, `targetHost` overrides the SSH host when it differs from the configuration name
