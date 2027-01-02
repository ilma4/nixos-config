{
  config,
  constants,
  pkgs,
  ...
}: let
  inherit (constants) keenetic;
  linkDNS = pkgs.writeShellApplication {
    name = "link-dns";
    runtimeInputs = [config.networking.networkmanager.package];
    text = builtins.readFile ./link-dns.sh;
  };

  # A generic wired profile can connect anywhere. Probe each link separately:
  # Wi-Fi and Ethernet may be on different LANs with the same gateway IP.
  refresh = pkgs.writeShellScript "refresh-home-lan" ''
    set -euo pipefail
    export LC_ALL=C
    exec 9>/run/i4-home-lan.lock
    ${pkgs.util-linux}/bin/flock 9
    fw() { ${pkgs.iptables}/bin/iptables -w "$@"; }
    # Revoke immediately on link changes and firewall reloads. Routine checks
    # keep verified links usable until the replacement rules are ready.
    if [[ ''${1:-} != periodic ]]; then
      fw -F i4-home-lan 2>/dev/null || fw -N i4-home-lan
    fi

    rules=()
    while read -r _ _ iface _; do
      [[ $iface =~ ^[a-zA-Z0-9_.-]+$ ]] || continue
      # Use a fresh ARP response, not a cached neighbour from a previous LAN.
      if ${pkgs.iputils}/bin/arping -I "$iface" -f -w 2 ${keenetic.host} |
        ${pkgs.gnugrep}/bin/grep -Fi 'reply from ${keenetic.host} [${keenetic.lan-mac}]' >/dev/null; then
        rules+=("-A i4-home-lan -i $iface -j ACCEPT")
      fi
    done < <(${pkgs.iproute2}/bin/ip -4 route show default via ${keenetic.host})

    # Declaring the chain with --noflush replaces only its contents.
    printf '%s\n' '*filter' ':i4-home-lan - [0:0]' "''${rules[@]}" COMMIT |
      ${pkgs.iptables}/bin/iptables-restore -w --noflush
  '';
in {
  # Populate i4-home-lan before firewall.nix adds rules that jump to it.
  networking.firewall.extraCommands = ''
    # Retire the previous generation's override on live switches, not just reboot.
    ${pkgs.iproute2}/bin/ip -4 rule del priority 5000 to ${constants.nas.lan-subnet} lookup 5000 2>/dev/null || true
    ${pkgs.iproute2}/bin/ip -4 route del ${constants.nas.lan-subnet} table 5000 2>/dev/null || true
    ${refresh} firewall
  '';

  # Detect silent gateway changes and retry failed probes without a link event.
  systemd.services.refresh-home-lan = {
    after = ["firewall.service"];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${refresh} periodic";
    };
  };
  systemd.timers.refresh-home-lan = {
    wantedBy = ["timers.target"];
    timerConfig = {
      OnBootSec = "30s";
      OnUnitInactiveSec = "30s";
      AccuracySec = "1s";
    };
  };

  networking.networkmanager.dispatcherScripts = [
    {
      source = pkgs.writeShellScript "home-lan-dispatcher" ''
        set -euo pipefail
        case "$2" in
          up|down|dhcp4-change|dhcp6-change|reapply|connectivity-change) exec ${refresh} ;;
        esac
      '';
    }
    {
      source = pkgs.writeShellScript "link-dns-dispatcher" ''
        set -euo pipefail
        # Never use DHCP-provided DNS as evidence for firewall access.
        case "$2" in
          up|dhcp4-change) exec ${linkDNS}/bin/link-dns ${constants.nas.pihole.lan-ip} "$1" ;;
        esac
      '';
    }
  ];
}
