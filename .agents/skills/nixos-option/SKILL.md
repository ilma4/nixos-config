---
name: nixos-option
description: Inspect a NixOS or embedded Home Manager option in a specific host's flake configuration. Use to find its declared default, effective value, type, and source files before editing a module.
---

# Inspect an option with nixos-option

From the repository root, select the **target host**, not necessarily the machine you are on. Pass the flake explicitly so the tool does not inspect `/etc/nixos` or a channel.

```sh
nixos-option --flake "path:$PWD#msi-modern" boot.initrd.systemd.network.wait-online.enable
```

Read **Default** as the module's declared default (if present) and **Value** as the merged result for this checkout. **Declared by** identifies the option's module; **Defined by** identifies where the effective setting comes from. This does not inspect the activated generation.

For discovery, query a parent path to list its children. For Home Manager, use the configured user on that host, not the local shell's user:

```sh
nixos-option --flake "path:$PWD#msi-modern" boot.initrd.systemd.network.wait-online
nixos-option --flake "path:$PWD#msi-modern" home-manager.users.ilma4.programs.neovim.enable
```

If an option is missing, check the host, spelling and module imports. A miss on one host is not proof that the option is absent from nixpkgs. For nix-darwin, package versions, JSON output, or a machine without flake-aware `nixos-option`, use the [nix-eval skill](../nix-eval/SKILL.md).
