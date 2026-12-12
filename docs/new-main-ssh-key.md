# Adding a new main SSH key

How to roll out a new key for `main-pub-keys` — the set of keys that grant SSH
access to all my devices.

> **Rule: always have a second backup key.** `main-pub-keys` must contain at
> least two keys stored in independent places (e.g. one in Secretive on the
> Mac, one in Bitwarden). If one of them is lost, you can still get in with
> the other and rotate. Never remove an old key before the new one is deployed
> **everywhere**, including the non-nix devices below.

## 1. Add the key to `constants.nix`

Append the public key to the `main-pub-keys` array in
[`constants.nix`](../constants.nix), with a comment saying where the private
key lives:

```nix
main-pub-keys = [
  # quicksilver secretive 'main-key'
  "ecdsa-sha2-nistp256 AAAA... ilya.malakhov4@gmail.com"

  # Bitwarden 'main-key'
  "ssh-ed25519 AAAA..."
];
```

All nix-managed hosts consume this array, so they get the new key on the next
rebuild (`nix-rebuild` locally, `i4-update-host` for remote hosts):

- `modules/base.nix` — `authorizedKeys` for my user
- `modules/initrd-ssh.nix` — initrd SSH (disk unlock)
- `hosts/nas/hoopsnake.nix`

## 2. Add the key to non-nix-configurable devices

These devices don't read `constants.nix` directly. Run the `bc250-keys`,
`keenetic-keys`, and `hetzner-keys` targets of `./utils/deploy-all.py`. The
combined `keys` command also deploys the separate GitHub key list. See the
[deployment guide](deployment.md#public-ssh-keys) for setup and status. For
other targets, install the key manually.

### Hetzner storage box (manual alternative)

Host: `u478838.your-storagebox.de`, port 23 (see `hetzer-storage` entry in
`hosts/quicksilver/ilma4-home.nix`).

Append the key to `~/.ssh/authorized_keys` on the box, e.g.:

```sh
ssh -p 23 u478838@u478838.your-storagebox.de install-ssh-key < /path/to/new-key.pub
```

or edit `.ssh/authorized_keys` over sftp / in the Hetzner Robot panel.

### amd-bc-250 (manual alternative)

Append the key to `~/.ssh/authorized_keys` on the device:

```sh
ssh-copy-id -i /path/to/new-key.pub ilma4@amd-bc-250
```

## 3. Verify

- Rebuild and switch nix-managed hosts, then confirm you can SSH into each of
  them with the new key.
- Update client `IdentityFile` settings that still point to the retiring key.
  On `msi-modern`, Home Manager selects separate keys for general SSH and
  GitHub in `hosts/msi-modern/ssh-tpm.nix`. With `IdentitiesOnly yes`, loading
  the new key into the agent is not enough. After applying the client config,
  test without `-i`, using `BatchMode=yes` for deployment targets.
- Confirm SSH access to each non-Nix device with the new
  key before retiring any old one.
