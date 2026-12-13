{
  config,
  constants,
  pkgs,
  ...
}: let
  host = constants.nas.matrix-host;
  stateDir = "/srv/tuwunel";
  containerDir = "/var/lib/tuwunel";
  port = 8008;
  serveBackendPort = 18008;
  configFile = pkgs.writeText "tuwunel.toml" ''
    [global]
    server_name = "${host}"
    database_path = "${containerDir}/db"

    [global.http.listen]
    address = "0.0.0.0"
    port = ${toString port}

    [global.well_known]
    client = "https://${host}"

    [global.registration]
    enable = false

    [global.federation]
    enable = false

    [global.rocksdb]
    allow_fallocate = false # The NAS uses Btrfs.

    [global.storage_provider.media.local]
    base_path = "${containerDir}/media"

    [global.admin]
    signal_execute = ["server checkpoint-database --path ${containerDir}/.checkpoint-next"]
  '';
in {
  dockerCompose.tuwunel.composeText = ''
    name: tuwunel
    services:
      tuwunel:
        image: ghcr.io/matrix-construct/tuwunel:v2.1.0
        container_name: tuwunel
        restart: unless-stopped
        stop_grace_period: 30m
        environment:
          TUWUNEL_CONFIG: /etc/tuwunel.toml
        volumes:
          - "${stateDir}:${containerDir}"
          - "${configFile}:/etc/tuwunel.toml:ro"
        ports:
          - "127.0.0.1:${toString serveBackendPort}:${toString port}"
        networks:
          - reverse_proxy
        labels:
          - "traefik.enable=true"
          - "traefik.docker.network=reverse_proxy"
          - "traefik.http.routers.tuwunel.rule=Host(`${host}`)"
          - "traefik.http.routers.tuwunel.entrypoints=websecure"
          - "traefik.http.routers.tuwunel.tls=true"
          - "traefik.http.services.tuwunel.loadbalancer.server.port=${toString port}"

    networks:
      reverse_proxy:
        external: true
  '';

  systemd.services.tuwunel.serviceConfig.TimeoutStopSec = "31min";

  systemd.services.tuwunel-tailscale = {
    description = "Serve Tuwunel over HTTPS inside the tailnet";
    wantedBy = ["multi-user.target"];
    requires = ["tailscaled.service"];
    wants = ["tuwunel.service"];
    after = ["tailscaled.service" "tuwunel.service"];
    partOf = ["tailscaled.service"];
    serviceConfig = {
      # Use a foreground Serve session so stopping this unit removes its route.
      # Port 443 on the same hostname is used by Obsidian LiveSync.
      ExecStart = "${config.services.tailscale.package}/bin/tailscale serve --yes --https=${toString constants.nas.matrix-tailscale-port} http://127.0.0.1:${toString serveBackendPort}";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.tmpfiles.rules = [
    "d ${stateDir} 0700 root root -"
    "d ${stateDir}/db 0700 root root -"
    "d ${stateDir}/media 0700 root root -"
  ];

  systemd.services.tuwunel-checkpoint = {
    description = "Create a Tuwunel RocksDB checkpoint for the NAS backup";
    after = ["tuwunel.service"];
    path = [pkgs.coreutils pkgs.podman];
    serviceConfig = {
      Type = "oneshot";
      TimeoutStartSec = "5min";
    };
    script = ''
      set -euo pipefail
      cd ${stateDir}
      if [[ ! -d .checkpoint-next ]]; then
        podman kill --signal USR2 tuwunel
        # RocksDB renames the temporary directory only once the checkpoint is complete.
        until [[ -d .checkpoint-next ]]; do sleep 1; done
      fi

      if [[ -d checkpoint ]]; then
        mv --exchange --no-copy -T .checkpoint-next checkpoint
        rm -rf -- .checkpoint-next
      else
        mv -T .checkpoint-next checkpoint
      fi
    '';
  };

  systemd.services.i4-backup = {
    wants = ["tuwunel-checkpoint.service"];
    after = ["tuwunel-checkpoint.service"];
  };

  # Back up the consistent checkpoint and separate media tree, not the live DB.
  i4.backup.excludes = ["${stateDir}/db" "${stateDir}/.checkpoint-next*"];
}
