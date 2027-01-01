{
  config,
  constants,
  lib,
  pkgs,
  ...
}: let
  inherit (constants) keenetic;
  subnet = constants.nas.lan-subnet;
  sshPorts = config.services.openssh.ports;
  llamaPort = toString config.services.llama-cpp.settings.port;

  # A generic wired profile can connect anywhere. Probe each link separately:
  # Wi-Fi and Ethernet may be on different LANs with the same gateway IP.
  refresh = pkgs.writeShellScript "refresh-home-lan" ''
    set -euo pipefail
    export LC_ALL=C
    exec 9>/run/i4-home-lan.lock
    ${pkgs.util-linux}/bin/flock 9
    fw() { ${pkgs.iptables}/bin/iptables -w "$@"; }
    fw -F i4-home-lan 2>/dev/null || fw -N i4-home-lan

    while read -r _ _ iface _; do
      # Use a fresh ARP response, not a cached neighbour from a previous LAN.
      if ${pkgs.iputils}/bin/arping -I "$iface" -f -w 2 ${keenetic.host} |
        ${pkgs.gnugrep}/bin/grep -Fi 'reply from ${keenetic.host} [${keenetic.lan-mac}]' >/dev/null; then
        fw -A i4-home-lan -i "$iface" -j ACCEPT
      fi
    done < <(${pkgs.iproute2}/bin/ip -4 route show default via ${keenetic.host})
  '';
in {
  services.openssh.openFirewall = false;
  networking.firewall.interfaces.${config.services.tailscale.interfaceName}.allowedTCPPorts = sshPorts;

  # Rebuild on firewall reload as well as when NetworkManager changes links.
  networking.firewall.extraCommands = ''
    ${refresh}
    ${lib.concatMapStringsSep "\n" (port: ''
        # Waydroid is trusted before the normal port rules, so exclude SSH first.
        ip46tables -w -I nixos-fw -i waydroid0 -p tcp --dport ${toString port} -j DROP
        iptables -w -A nixos-fw -s ${subnet} -p tcp --dport ${toString port} -j i4-home-lan
      '')
      sshPorts}
    iptables -w -A nixos-fw -s ${subnet} -p tcp --dport ${llamaPort} -j i4-home-lan
    # AusweisApp smartphone card reader discovery.
    iptables -w -A nixos-fw -s ${subnet} -p udp --dport 24727 -j i4-home-lan
  '';

  networking.networkmanager.dispatcherScripts = [
    {
      source = pkgs.writeShellScript "home-lan-dispatcher" ''
        set -euo pipefail
        case "$2" in
          up|down|dhcp4-change|reapply|connectivity-change) exec ${refresh} ;;
        esac
      '';
    }
  ];
}
