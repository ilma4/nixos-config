# Tuwunel on the NAS

On the tailnet, enter `https://nas.tail09544e.ts.net:8443` as the homeserver
URL. Tailscale Serve supplies a publicly trusted certificate, but the endpoint
is private to the tailnet. Enable Tailscale DNS on the client so this name
resolves to the NAS's Tailscale IP. Obsidian LiveSync keeps port 443.

The LAN endpoint remains `https://matrix.ilma4.home.arpa`; clients using it
need the NAS's local DNS and must trust its Traefik certificate. Some TLS
clients, including iamb, reject this self-signed certificate. Use the Tailscale
URL for those clients without disabling TLS verification.

This is a private homeserver: federation and self-service registration are
disabled. The Matrix server name remains `matrix.ilma4.home.arpa` on both
endpoints; user and room IDs do not change.

## Cutover and accounts

Before switching from Zulip, run `sudo systemctl start zulip-db-dump.service`
and verify that a NAS backup includes the fresh dump and `/srv/zulip/data`.
The switch does not import Zulip accounts or history, or remove its stored data
or encrypted secrets.

After applying the NAS configuration, check the endpoints:

```sh
curl -fsS https://matrix.ilma4.home.arpa/_matrix/client/versions
curl -fsS https://matrix.ilma4.home.arpa/.well-known/matrix/client
curl -fsS https://nas.tail09544e.ts.net:8443/_matrix/client/versions
```

To create the first user, stop the container briefly and run the admin command
against the same data and configuration. It prints a generated password; keep it
private. The first user becomes an admin. For further users, use
`!admin users create-user <username>` in the Matrix admin room.

```sh
sudo podman stop tuwunel
sudo podman run --rm --network reverse_proxy --volumes-from tuwunel \
  -e TUWUNEL_CONFIG=/etc/tuwunel.toml \
  "$(sudo podman inspect --format '{{.Image}}' tuwunel)" \
  --maintenance --execute 'users create-user alice' --execute 'server shutdown'
sudo podman start tuwunel
```

## iamb on msi-modern

Home Manager configures iamb to use the Tailscale URL in the default `nas`
profile for `@ilma4:matrix.ilma4.home.arpa`. Existing sessions still work.
If this account doesn't exist yet, create
`ilma4` using the account instructions above (`alice` is only an example).
After applying the laptop configuration, run `iamb`, then press `p` on first
launch to sign in with the Matrix password. No password is stored in the Nix
configuration.

On the NAS, `tuwunel-tailscale.service` forwards to Tuwunel's loopback-only
port 18008. To verify the foreground Serve route, run
`sudo tailscale serve status --json` and check the HTTPS endpoint
from a tailnet client. If the service cannot start, confirm that HTTPS
Certificates and MagicDNS are enabled in the tailnet. Do not enable Funnel.

## Alertmanager notifications

Alertmanager sends notifications to both ntfy and the private
`#alerts:matrix.ilma4.home.arpa` room. The room is invite-only and not
end-to-end encrypted. The regular Matrix account
`@alertmanager:matrix.ilma4.home.arpa` posts alerts. `@admin:matrix.ilma4.home.arpa`
owns the room and administers the homeserver; `ilma4` is the daily-use account.

Each alert occurrence (fingerprint and start time) starts a separate thread.
Changes and resolutions are replies in that thread, and identical repeats are
skipped. Keep `/var/lib/alertmanager-matrix` on the NAS to preserve thread
associations across restarts. The bridge only listens on NAS loopback.

The bridge's access token is stored in SOPS, not in the service configuration.
To rotate it, obtain a new Matrix login token for `alertmanager`, pipe it into
`hosts/nas/prometheus/create-secrets.sh` from a checkout with SOPS key access,
apply the NAS configuration, and revoke the old Matrix session.

## Backups

`tuwunel-checkpoint.service` takes an online RocksDB checkpoint before each NAS
Restic run. Restic copies `/srv/tuwunel/checkpoint` and `/srv/tuwunel/media`,
not the live database. If checkpointing fails, Restic still runs and keeps the
last available checkpoint. Check the checkpoint unit's journal and the
checkpoint's modification time to confirm freshness.

For recovery, stop Tuwunel and preserve the current data. Restore the checkpoint
as `/srv/tuwunel/db` and restore the corresponding media directory. Before
starting the regular container, use the same one-off invocation as for account
creation, replacing the account command with
`--execute 'users clear-one-time-keys'`. This prevents clients from receiving
already-used encryption keys after a restore.
