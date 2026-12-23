# NAS `/srv` backup (nas-server)

`hosts/nas/nas.nix` uses `modules/backup` (`i4.backup`, run as root at
04:00 daily) with three repositories:

| Repo | Location | Password | Role |
| --- | --- | --- | --- |
| local (staging) | `/mnt/ssd/restic-server` | `restic/server` | Snapshots of `/srv` (plus `/var/lib/mail-archive` via `hosts/nas/mail-archive.nix`) are created here first. |
| `hdd` | `/mnt/hdd/restic-server` | `restic/server` | Durable local copy; `restic copy` from the staging repo. Pre-existing repo, unchanged password. |
| `hetzner` | `rclone:/home/nas-server` | `restic_password/nas_server_hetzner` | Off-site copy on the Hetzner Storage Box, served append-only. |

No `keepWithin` is set (preserving the previous behaviour), so the module
does not prune any repo; prune the SSD staging repo manually if it grows.

## Hetzner access

The Hetzner repo has its own ECDSA P-384 SSH key
(`backup-ssh-keys.nas-to-hetzer-storage-nas-server`), separate from the
quicksilver/msi-modern key. Once its public key is set in
`constants.nix:nasToHetznerStorageNasServerPublicKey`,
`protected-ssh-keys.hetzner-keys` installs it on the Storage Box as:

```
restrict,command="rclone serve restic --stdio --append-only /home/nas-server" <key>
```

so it can only append to `/home/nas-server` and cannot touch the
`/home/restic` repo or any other path.

## First-time setup

1. Generate the key and Hetzner repo password:

   ```sh
   ./hosts/nas/create-secrets.sh
   ```

2. Paste the printed public key into
   `constants.nix:nasToHetznerStorageNasServerPublicKey`.
3. Rebuild the NAS configuration (`i4-update-host .#nas`). This deploys
   the sops secrets and the new `i4.backup` remote repos.
4. Install the restricted key on the Storage Box:

   ```sh
   ./utils/deploy-all.py hetzner-keys
   ```

5. Initialize the new repos (the existing HDD repo is the chunker source;
   the SSD and Hetzner repos are created if missing) and run one backup:

   ```sh
   sudo systemctl start i4-backup-init-local.service
   sudo systemctl start i4-backup.service
   journalctl -u i4-backup
   ```

The `i4-backup.timer` then copies each new snapshot SSD → HDD → Hetzner
daily. Daily `i4-backup-metrics-*` services also cover the new repos.
