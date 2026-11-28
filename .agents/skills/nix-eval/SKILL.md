---
name: nix-eval
description: Query this repository's locked flake for host-specific package versions, effective settings, and option defaults. Use for NixOS, nix-darwin, and embedded Home Manager when you need exact attributes or JSON output.
---

# Evaluate the locked host configuration

Run from the repository root. Use `path:.` for this checkout, not `nixpkgs#` or `<nixpkgs>`. Select the host whose modules, platform and overlays matter. List host names if needed:

```sh
nix eval --no-update-lock-file --json 'path:.#nixosConfigurations' --apply builtins.attrNames
nix eval --no-update-lock-file --json 'path:.#darwinConfigurations' --apply builtins.attrNames
```

For a package from the host's `pkgs`, query the derivation's version. If the module uses a different input or overrides its package, query the selected package option instead. Availability in `pkgs` does not imply installation.

```sh
nix eval --no-update-lock-file --raw 'path:.#nixosConfigurations.msi-modern.pkgs.brave.version'
```

For a setting, read **config** for the merged value and **options** for declaration metadata. Not every option declares a default; do not substitute `false` or `null` for a missing default. Select just the fields you need instead of serializing the whole module tree:

```sh
nix eval --no-update-lock-file --json 'path:.#darwinConfigurations.quicksilver' --apply '
  h: let o = h.options.nix.optimise.automatic; in
  { value = h.config.nix.optimise.automatic; type = o.type.description; }
  // h.pkgs.lib.optionalAttrs (o ? default) { inherit (o) default; }'
```

Home Manager is embedded here: read the user's value under the host's `config.home-manager.users`. For simple option metadata, ask the user submodule type for its options:

```sh
nix eval --no-update-lock-file --json 'path:.#nixosConfigurations.msi-modern' --apply '
  h: let opts = h.options.home-manager.users.type.getSubOptions []; in {
    value = h.config.home-manager.users.ilma4.programs.neovim.enable;
    default = opts.programs.neovim.enable.default;
  }'
```

Use `--raw` for strings and `--json` for booleans, lists and records. Add `--offline` if the inputs are already in the store. A missing input or evaluation error is not a “not found” result: report the error rather than guessing. Evaluation describes the checkout; it does not build or switch the host.
