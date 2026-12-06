# nixos-config

See [deployment and status](docs/deployment.md) for rolling out hosts, SSH
keys, Tailscale policy, and the recovery ISO.

`nix-rebuild` switches the local configuration from a private temporary source
snapshot. It includes edited and new files unless they match `.gitignore`, and
passes the snapshot to Nix as a `path:` flake. The original checkout and index are
left alone, and any lock-file changes made by the rebuild stay in the temporary
copy. Run `nix flake update` in the checkout to persist input updates.
