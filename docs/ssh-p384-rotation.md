# Deploying the SSH P-384 key rotation

The Bitwarden login and GitHub keys stay Ed25519. The new service keys
are configured in Nix, with their private halves in `secrets/example.yaml`.

## Service keys

1. Run `./utils/deploy-all.py hetzner-keys` to add the new restricted key
   on the Storage Box before deploying the NAS. Don't remove extra keys yet.
2. Plan to verify and pin the new [initrd host keys](#initrd-host-keys)
   on `nas` and `msi-modern` before rebooting either host.
3. Deploy `nas`, then `msi-modern`, then `quicksilver`. This authorizes
   the new backup key on the NAS before either backup client switches to
   it. Between the NAS and laptop deployments, the remote builder won't
   accept the new key; use local builds for the cutover.
4. Run the [remote builder check](nas-remote-builder.md), verify that both
   backup clients can reach the NAS staging repository, and verify the
   Hetzner relay to `/home/restic`. Only then remove the old restricted
   relay key from the Storage Box. Leave the separate `/home/nas-server` key alone.

To avoid a service interruption, temporarily authorize both keys with
identical restrictions on the destination before switching the clients.
Never add a service key as an unrestricted login key.

## Initrd host keys

On `nas` and `msi-modern`, the first `nixos-rebuild boot` or `switch`
generates the separate disk-unlock SSH key if it doesn't exist, before
the bootloader copies it into the initrd. Don't skip pre-switch checks
with `NIXOS_NO_CHECK=1` on this first deployment.

To provision the key manually before deployment instead, run these first
two commands only if the P-384 key is missing. In either case, inspect
the public key and fingerprint on the host. Do not reuse a stage-2 key.

```sh
sudo install -d -m 0700 /etc/secrets/initrd
sudo ssh-keygen -t ecdsa -b 384 -N '' -f /etc/secrets/initrd/ssh_host_ecdsa_p384_key
sudo cat /etc/secrets/initrd/ssh_host_ecdsa_p384_key.pub
sudo ssh-keygen -lf /etc/secrets/initrd/ssh_host_ecdsa_p384_key.pub
```

Pin the verified public key for the initrd endpoint in your SSH client
before rebooting. Keep console access and the old initrd generation
available until you've verified a disk unlock with strict host-key
checking. The TPM-backed stage-2 identities are unchanged.

OpenClaw and the troubleshooting ISO generate file-backed P-384 host keys.
Verify their new fingerprints locally before updating any saved client pins.
The BC250 recovery image keeps its existing pinned P-384 identity.
