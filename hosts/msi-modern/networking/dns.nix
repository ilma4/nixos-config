{
  config,
  constants,
  pkgs,
  ...
}: let
  linkDNS = pkgs.writeShellApplication {
    name = "link-dns";
    runtimeInputs = [config.networking.networkmanager.package];
    text = builtins.readFile ./link-dns.sh;
  };
in {
  networking.networkmanager.dispatcherScripts = [
    {
      source = pkgs.writeShellScript "link-dns-dispatcher" ''
        set -euo pipefail
        case "$2" in
          up|dhcp4-change) exec ${linkDNS}/bin/link-dns ${constants.nas.pihole.lan-ip} "$1" ;;
        esac
      '';
    }
  ];
}
