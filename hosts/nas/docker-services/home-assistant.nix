{
  config,
  constants,
  lib,
  pkgs,
  ...
}: let
  CONFIG_DIR = "/srv/homeassistant";
  keenetic = constants.keenetic;
  adapterName = "home-assistant-keenetic";
  guardName = "${adapterName}-guard";
  clientSlice = "homeassistant.slice";
  adapterPort = 2323;
  nftTable = "ha_keenetic_adapter";
  secretFile = ../../../secrets/home-assistant-keenetic.yaml;
  adapterSecret = {
    sopsFile = secretFile;
    restartUnits = ["${adapterName}.service"];
  };
  knownHosts = pkgs.writeText "keenetic-adapter-known-hosts" ''
    [${keenetic.host}]:${toString keenetic.port} ${keenetic.host-public-key}
  '';
  adapterConfig = pkgs.writeText "keenetic-adapter-config.json" (builtins.toJSON {
    ssh = lib.getExe pkgs.openssh;
    known_hosts = knownHosts;
    port = adapterPort;
    router_port = keenetic.port;
    destination = "${keenetic.user}@${keenetic.host}";
    patterns = keenetic.home-assistant-commands;
  });
  # Resolve the live slice's cgroup ID after systemd starts it, not at build time.
  guardRules = pkgs.writeText "keenetic-adapter-guard.nft" ''
    destroy table inet ${nftTable}
    table inet ${nftTable} {
      chain output {
        type filter hook output priority filter; policy accept;
        ip daddr 127.0.0.1 tcp dport ${toString adapterPort} socket cgroupv2 level 1 "${clientSlice}" accept
        ip daddr 127.0.0.1 tcp dport ${toString adapterPort} reject with tcp reset
      }
    }
  '';
  cutover = pkgs.writeShellScriptBin "home-assistant-keenetic-cutover" ''
    set -euo pipefail
    if [[ $# -ne 1 || $1 != enable && $1 != rollback ]]; then
      echo "Usage: sudo home-assistant-keenetic-cutover enable|rollback" >&2
      exit 1
    fi
    if [[ $EUID -ne 0 ]]; then
      echo "Run the cutover as root." >&2
      exit 1
    fi
    state="$(${lib.getExe' pkgs.systemd "systemctl"} show --property=ActiveState --value home-assistant.service)"
    containers="$(${lib.getExe pkgs.podman} ps --filter 'name=^home-assistant$' --format '{{.Names}}')"
    if [[ "$state" != inactive || -n "$containers" ]]; then
      echo "Stop home-assistant.service before editing its config entry." >&2
      exit 1
    fi
    exec ${lib.getExe pkgs.python3} ${./keenetic-adapter/cutover.py} \
      ${CONFIG_DIR}/.storage/core.config_entries \
      ${config.sops.secrets."home-assistant-keenetic/adapter-password".path} \
      ${keenetic.host} ${toString adapterPort} "$1"
  '';
in {
  users.users.homeassistant = {
    isSystemUser = true;
    uid = 990;
    group = "homeassistant";
  };
  users.groups.homeassistant.gid = 986;

  i4.nasFirewall.lanTCP = [8123];
  i4.nasFirewall.proxyTCP = [8123];
  dockerCompose.home-assistant.composeText = ''
    name: home-assistant
    x-podman:
      pod_args: ["--infra=false", "--share=", "--cgroup-parent=${clientSlice}"]
    services:
      home-assistant:
        container_name: home-assistant
        image: "ghcr.io/home-assistant/home-assistant:stable"
        volumes:
          - ${CONFIG_DIR}:/config
          - /etc/localtime:/etc/localtime:ro
          - /run/dbus:/run/dbus:ro
        labels:
          - "traefik.enable=true"
          - "traefik.http.routers.home-assistant.rule=Host(`home-assistant.ilma4.home.arpa`)"
          - "traefik.http.routers.home-assistant.entrypoints=websecure"
          - "traefik.http.routers.home-assistant.tls=true"
          - "traefik.http.services.home-assistant.loadbalancer.server.port=8123"
        network_mode: host
        restart: unless-stopped
        privileged: true
  '';

  systemd.slices.homeassistant.description = "Dedicated Home Assistant container slice";
  systemd.services.home-assistant = {
    after = [clientSlice];
    requires = [clientSlice];
  };

  sops.secrets."home-assistant-keenetic/ssh-key" = adapterSecret // {key = "ssh_private_key";};
  sops.secrets."home-assistant-keenetic/adapter-password" = adapterSecret // {key = "adapter_password";};
  environment.systemPackages = [cutover];

  systemd.services.${guardName} = {
    description = "Limit the Keenetic adapter to the Home Assistant cgroup";
    after = [clientSlice "nftables.service"];
    bindsTo = [clientSlice "nftables.service"];
    partOf = ["nftables.service"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${lib.getExe pkgs.nftables} -f ${guardRules}";
      ExecStop = "${lib.getExe pkgs.nftables} destroy table inet ${nftTable}";
    };
  };

  systemd.services.${adapterName} = {
    description = "Home Assistant Keenetic Telnet-to-SSH adapter";
    wantedBy = ["multi-user.target"];
    after = ["${guardName}.service" "network-online.target"];
    bindsTo = ["${guardName}.service"];
    partOf = ["${guardName}.service"];
    wants = ["network-online.target"];
    serviceConfig = {
      ExecStart = "${lib.getExe pkgs.python3} ${./keenetic-adapter/adapter.py} ${adapterConfig}";
      Restart = "on-failure";
      DynamicUser = true;
      RuntimeDirectory = adapterName;
      LoadCredential = [
        "ssh-key:${config.sops.secrets."home-assistant-keenetic/ssh-key".path}"
        "adapter-password:${config.sops.secrets."home-assistant-keenetic/adapter-password".path}"
      ];
      RestrictAddressFamilies = ["AF_INET" "AF_UNIX"];
      IPAddressDeny = "any";
      IPAddressAllow = ["localhost" keenetic.host];
      NoNewPrivileges = true;
      PrivateDevices = true;
      ProtectSystem = "strict";
      ProtectHome = true;
    };
  };

  systemd.tmpfiles.rules = [
    "d /srv/homeassistant 0755 root root -"
  ];
}
