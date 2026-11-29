# Zulip on the NAS

Zulip is served at https://zulip.ilma4.home.arpa using the NAS Traefik certificate. The initial service credentials are in the encrypted `secrets/zulip.yaml` file. The credentials script can initialize that file for a fresh deployment. Keep the existing credentials when reusing the database and RabbitMQ volumes.

## First startup

1. After applying the NAS configuration, check the application from the NAS and verify that Traefik serves the Zulip API over HTTPS.

   ```sh
   sudo podman exec zulip curl -fsS http://127.0.0.1/health
   curl -fsS https://zulip.ilma4.home.arpa/api/v1/server_settings
   ```

   Zulip restricts `/health` to internal probes. A browser request through Traefik can return HTTP 403 even when both checks pass.
2. On the NAS, generate a single-use organization creation link.

   ```sh
   sudo podman exec --user zulip zulip /home/zulip/deployments/current/manage.py generate_realm_creation_link
   ```

3. Open the link and set up the organization on the main hostname and the administrator's local password. The server uses local accounts without outbound email.
4. Create a private `alerts` channel. Create an **Incoming webhook** bot for Prometheus Alertmanager and give it permission to post to that channel. Generate the URL for the Prometheus Alertmanager integration.
5. On a machine that can decrypt the repository's shared sops file, run `./scripts/zulip/create-secrets.sh webhook` and paste the integration URL into the hidden prompt. The URL contains the bot's API key. Treat Zulip's access logs as sensitive because they can also contain the URL.
6. Apply the updated NAS configuration. Alertmanager loads the webhook URL from its runtime secret and sends both firing and resolved notifications to Zulip and ntfy.

To verify delivery, post a synthetic alert to the local Alertmanager API at `http://127.0.0.1:9093/api/v2/alerts`. Set a unique `alertname`, `host`, and `instance` and give the alert a future `endsAt`. After it fires, post the same labels and `startsAt` with `endsAt` set to the current time. Check both destinations after the configured group wait (30 seconds) and group interval (5 minutes).

## Data and backups

Zulip uploads and configuration live under `/srv/zulip/data`. Before each NAS Restic run, `zulip-db-dump.service` writes a PostgreSQL 17 dump to `/srv/zulip/database.dump`. On failure it leaves the previous dump in place and Restic continues. Check the dump unit's journal and the dump's modification time when investigating backup freshness.
