{
  constants,
  pkgs,
  ...
}: let
  inherit (constants) keenetic;
  subnet = constants.nas.lan-subnet;

  # A generic wired profile can connect anywhere. Probe each link separately:
  # Wi-Fi and Ethernet may be on different LANs with the same gateway IP.
  refresh = pkgs.writeShellScript "refresh-home-lan" ''
    set -euo pipefail
    export LC_ALL=C
    exec 9>/run/i4-home-lan.lock
    ${pkgs.util-linux}/bin/flock 9
    fw() { ${pkgs.iptables}/bin/iptables -w "$@"; }
    ip4() { ${pkgs.iproute2}/bin/ip -4 "$@"; }
    # Look up only the verified link before Tailscale, never the main table:
    # another link may have a lower metric and the same connected subnet.
    rule=(priority 5000 to ${subnet})
    revoke_route() {
      ip4 rule del "''${rule[@]}" lookup 5000 2>/dev/null || true
      ip4 route del ${subnet} table 5000 2>/dev/null || true
    }
    # Remove the old unconditional preference on live upgrades.
    ip4 rule del "''${rule[@]}" lookup main suppress_prefixlength 0 2>/dev/null || true
    # Revoke immediately on link changes and firewall reloads. Routine checks
    # keep verified links usable until the replacement rules are ready.
    if [[ ''${1:-} != periodic ]]; then
      revoke_route
      fw -F i4-home-lan 2>/dev/null || fw -N i4-home-lan
    fi

    rules=()
    preferred=

    while read -r _ _ iface _; do
      [[ $iface =~ ^[a-zA-Z0-9_.-]+$ ]] || continue
      # Use a fresh ARP response, not a cached neighbour from a previous LAN.
      if ${pkgs.iputils}/bin/arping -I "$iface" -f -w 2 ${keenetic.host} |
        ${pkgs.gnugrep}/bin/grep -Fi 'reply from ${keenetic.host} [${keenetic.lan-mac}]' >/dev/null; then
        rules+=("-A i4-home-lan -i $iface -j ACCEPT")
        # Default routes are listed in metric order (Ethernet before Wi-Fi).
        if [[ -z $preferred ]]; then preferred=$iface; fi
      fi
    done < <(ip4 route show default via ${keenetic.host})

    if [[ -z $preferred ]]; then
      revoke_route
    elif ip4 route replace ${subnet} dev "$preferred" scope link table 5000; then
      if [[ -z $(ip4 rule show "''${rule[@]}" lookup 5000) ]]; then
        ip4 rule add "''${rule[@]}" lookup 5000
      fi
    else
      revoke_route
    fi

    # Declaring the chain with --noflush replaces only its contents.
    printf '%s\n' '*filter' ':i4-home-lan - [0:0]' "''${rules[@]}" COMMIT |
      ${pkgs.iptables}/bin/iptables-restore -w --noflush
  '';
in {
  # Populate i4-home-lan before firewall.nix adds rules that jump to it.
  networking.firewall.extraCommands = ''
    ${refresh}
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
          up|down|dhcp4-change|reapply|connectivity-change) exec ${refresh} ;;
        esac
      '';
    }
  ];
}
