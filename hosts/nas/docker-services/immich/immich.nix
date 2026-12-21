{
  config,
  constants,
  pkgs,
  ...
}: let
  immich-version = "v4.0.0";
  serveBackendPort = 12283;
  secretName = "immich/db_password";
  publicEnvFile = pkgs.copyPathToStore ./.env;
in {
  sops.secrets.${secretName} = {};

  sops.templates."immich-secret.env" = {
    content = ''
      DB_PASSWORD=${config.sops.placeholder.${secretName}}
      POSTGRES_PASSWORD=${config.sops.placeholder.${secretName}}
    '';
    mode = "0400";
    owner = "root";
    group = "root";
    restartUnits = ["immich.service"];
  };

  dockerCompose.immich = {
    composeText = builtins.readFile ./docker-compose.yml;
    envFile = publicEnvFile;
    environment = {
      IMMICH_VERSION = immich-version;
      IMMICH_ENV_FILE = toString publicEnvFile;
      IMMICH_SECRET_ENV_FILE = config.sops.templates."immich-secret.env".path;
      IMMICH_SERVE_BACKEND_PORT = toString serveBackendPort;
    };
  };

  systemd.services.immich-tailscale = {
    description = "Serve Immich over HTTPS inside the tailnet";
    wantedBy = ["multi-user.target"];
    requires = ["tailscaled.service"];
    wants = ["immich.service"];
    after = ["tailscaled.service" "immich.service"];
    partOf = ["tailscaled.service"];
    serviceConfig = {
      # Use a foreground session so stopping this unit removes only this Serve route.
      ExecStart = "${config.services.tailscale.package}/bin/tailscale serve --yes --https=${toString constants.nas.immich-tailscale-port} http://127.0.0.1:${toString serveBackendPort}";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  # TODO: setup proper UID and GID for postgres, currently it runs as 999:999, but directory is mounted as root:root causing permission issues
  systemd.tmpfiles.rules = [
    "d /srv/immich/library 700 root root -"
    "d /srv/immich/postgres 700 999 999 -"
  ];
}
