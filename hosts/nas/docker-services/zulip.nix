{
  config,
  constants,
  lib,
  myLib,
  pkgs,
  ...
}: let
  host = constants.nas.zulip-host;
  stateDir = "/srv/zulip";
  secretsFile = myLib.secrets + "/zulip.yaml";
  secretNames = ["postgres_password" "rabbitmq_password" "redis_password" "memcached_password" "secret_key"];
in {
  dockerCompose.zulip.composeText = ''
    name: zulip
    services:
      zulip:
        image: ghcr.io/zulip/zulip-server:13.3-0
        container_name: zulip
        restart: unless-stopped
        environment:
          SETTING_EXTERNAL_HOST: "${host}"
          SETTING_ZULIP_ADMINISTRATOR: "ilya.malakhov4@gmail.com"
          SETTING_SEND_LOGIN_EMAILS: "False"
          SETTING_OPEN_REALM_CREATION: "False"
          SETTING_REMOTE_POSTGRES_HOST: database
          SETTING_MEMCACHED_LOCATION: "memcached:11211"
          SETTING_RABBITMQ_HOST: rabbitmq
          SETTING_REDIS_HOST: redis
          LOADBALANCER_IPS: "${constants.nas.traefik-ip}"
          AUTO_BACKUP_ENABLED: "False"
        volumes:
          - "${stateDir}/data:/data"
        secrets:
    ${lib.concatMapStrings (name: "      - zulip__${name}\n") secretNames}
        depends_on:
          - database
          - rabbitmq
          - redis
          - memcached
        networks:
          - default
          - reverse_proxy
        labels:
          - "traefik.enable=true"
          - "traefik.docker.network=reverse_proxy"
          - "traefik.http.routers.zulip.rule=Host(`${host}`)"
          - "traefik.http.routers.zulip.entrypoints=websecure"
          - "traefik.http.routers.zulip.tls=true"
          - "traefik.http.services.zulip.loadbalancer.server.port=80"
        ulimits:
          nofile:
            soft: 1000000
            hard: 1048576

      database:
        image: docker.io/library/postgres:17-bookworm
        container_name: zulip-database
        restart: unless-stopped
        environment:
          POSTGRES_DB: zulip
          POSTGRES_USER: zulip
          POSTGRES_PASSWORD_FILE: /run/secrets/zulip__postgres_password
        secrets:
          - zulip__postgres_password
        volumes:
          - postgresql-17:/var/lib/postgresql/data

      rabbitmq:
        image: docker.io/library/rabbitmq:4.2
        hostname: zulip-rabbitmq
        restart: unless-stopped
        environment:
          RABBITMQ_DEFAULT_USER: zulip
        command:
          - sh
          - -euc
          - |
            export RABBITMQ_DEFAULT_PASS="$$(cat /run/secrets/zulip__rabbitmq_password)"
            exec docker-entrypoint.sh rabbitmq-server
        secrets:
          - zulip__rabbitmq_password
        volumes:
          - rabbitmq:/var/lib/rabbitmq

      redis:
        image: docker.io/library/redis:8-alpine
        restart: unless-stopped
        command:
          - sh
          - -euc
          - |
            exec docker-entrypoint.sh redis-server --requirepass "$$(cat /run/secrets/zulip__redis_password)"
        secrets:
          - zulip__redis_password
        volumes:
          - redis:/data

      memcached:
        image: docker.io/library/memcached:1.6-alpine
        hostname: memcached
        restart: unless-stopped
        environment:
          SASL_CONF_PATH: /home/memcache/memcached.conf
          MEMCACHED_SASL_PWDB: /home/memcache/memcached-sasl-db
        command:
          - sh
          - -euc
          - |
            umask 077
            password=$$(cat /run/secrets/zulip__memcached_password)
            printf 'mech_list: plain\n' > "$$SASL_CONF_PATH"
            printf 'zulip@%s:%s\n' "$$HOSTNAME" "$$password" localhost "$$password" > "$$MEMCACHED_SASL_PWDB"
            exec memcached -S
        secrets:
          - zulip__memcached_password

    networks:
      default:
        internal: true
      reverse_proxy:
        external: true

    volumes:
      postgresql-17:
      rabbitmq:
      redis:

    secrets:
    ${lib.concatMapStrings (name: "  zulip__${name}:\n    file: ${builtins.toJSON config.sops.secrets."zulip/${name}".path}\n") secretNames}
  '';

  sops.secrets = lib.genAttrs (map (name: "zulip/${name}") secretNames) (name: {
    sopsFile = secretsFile;
    # The upstream Memcached image starts as UID/GID 11211.
    gid = if name == "zulip/memcached_password" then 11211 else 0;
    mode = if name == "zulip/memcached_password" then "0440" else "0400";
  });

  systemd.tmpfiles.rules = [
    "d ${stateDir} 0700 root root -"
    "d ${stateDir}/data 0755 root root -"
  ];

  systemd.services.zulip-db-dump = {
    description = "Dump the Zulip database for the NAS backup";
    after = ["zulip.service"];
    serviceConfig = {
      Type = "oneshot";
      TimeoutStartSec = "5min";
    };
    script = ''
      set -euo pipefail
      umask 077
      dump=$(mktemp ${stateDir}/.database.dump.XXXXXX)
      trap 'rm -f "$dump"' EXIT
      ${pkgs.podman}/bin/podman exec --user postgres zulip-database pg_dump -Fc -U zulip -d zulip > "$dump"
      mv -f "$dump" ${stateDir}/database.dump
    '';
  };

  systemd.services.i4-backup = {
    wants = ["zulip-db-dump.service"];
    after = ["zulip-db-dump.service"];
  };

  i4.backup.excludes = ["${stateDir}/.database.dump.*"];
}
