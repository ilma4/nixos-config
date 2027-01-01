{
  lib,
  pkgs,
  config,
  ...
}: let
  inherit (lib) mkOption types mapAttrs;
  cfg = config.dockerCompose;
  enabledComposeServices = lib.filterAttrs (_: svc: svc.enable) cfg;
in {
  imports = [
    ./docker-compose-auto-update.nix
    ./docker-compose-journalctl.nix
  ];

  options = {
    i4.dockerComposeEnable = lib.mkEnableOption "Enable my docker compose services";

    dockerCompose = mkOption {
      type = types.attrsOf (types.submodule (_: {
        options = {
          enable = mkOption {
            type = types.bool;
            default = true;
          };
          composeText = mkOption {
            type = lib.types.str;
          };
          openTCPPorts = mkOption {
            type = types.listOf types.port;
            default = [];
            description = "Host firewall TCP ports opened while this Compose project is enabled. Does not publish container ports.";
          };
          environment = mkOption {
            type = types.attrsOf types.str;
            default = {};
          };
          envFile = mkOption {
            type = lib.types.nullOr lib.types.path;
            default = null;
          };
          upArgs = mkOption {
            type = types.listOf types.str;
            default = [];
          };
          pullImages = mkOption {
            type = types.bool;
            default = true;
            description = "Pull registry images at startup and during weekly updates. Disable for locally built images.";
          };
        };
      }));
      default = {};
    };
  };

  config = lib.mkIf config.i4.dockerComposeEnable {
    networking.firewall.allowedTCPPorts =
      lib.concatMap (svc: svc.openTCPPorts) (builtins.attrValues enabledComposeServices);

    systemd.targets.docker-compose = {
      description = "Target for all docker-compose services";
      wantedBy = ["multi-user.target"];
    };

    systemd.services =
      mapAttrs
      (name: svc: let
        composeFile = pkgs.writeText "docker-compose-${name}.yml" svc.composeText;
        compose =
          "${pkgs.podman}/bin/podman compose --file ${composeFile}"
          + (
            if (svc.envFile != null)
            then " --env-file '${svc.envFile}'"
            else ""
          );
        upArgs = lib.concatStringsSep " " svc.upArgs;
      in {
        after = ["network-online.target" "podman.socket" "${config.systemd.services.podman-network-reverse_proxy.name}"];
        wants = ["network-online.target"];
        requires = ["podman.socket" "${config.systemd.services.podman-network-reverse_proxy.name}"];

        path = [pkgs.podman pkgs.podman-compose];
        restartTriggers = [
          pkgs.podman
          pkgs.podman-compose
          composeFile
        ];

        environment = svc.environment;

        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${compose} up --detach${lib.optionalString svc.pullImages " --pull"} ${upArgs}";
          ExecStop = "${compose} down";
          Restart = "on-failure";
        };

        wantedBy = ["docker-compose.target"];
        partOf = ["docker-compose.target"];
      })
      enabledComposeServices;
  };
}
