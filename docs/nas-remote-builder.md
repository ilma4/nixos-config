# NAS remote builder

The NAS can send eligible `x86_64-linux` builds to `msi-modern.local` over
LAN SSH (up to two concurrent remote jobs). Local build slots stay enabled
so the NAS can still build when the laptop is asleep or away. No Tailscale
hostname is configured for the builder.

For initial setup, deploy `msi-modern` first, then `nas`. For the combined
P-384 cutover, use the [rotation guide](ssh-p384-rotation.md#service-keys).
On the NAS, check the connection with:

```sh
sudo nix store info --store 'ssh-ng://nix-builder@msi-modern.local?ssh-key=/run/secrets/nas-msi-modern-builder-ssh-key'
```

The laptop pins this account to the NAS's LAN IPv4 address and the dedicated
key. The NAS pins the laptop's TPM-backed SSH host key. If the laptop's host
key changes, verify the new key locally before updating
`msi-modern-host-public-key` in `constants.nix`.
