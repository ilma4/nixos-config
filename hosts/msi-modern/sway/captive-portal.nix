{
  lib,
  pkgs,
  ...
}: {
  # When NetworkManager detects a captive portal, open an HTTP page so the
  # network can redirect the browser to its login page. This is common on
  # public Wi-Fi in cafés and on public transport.
  systemd.user.services.captive-portal = let
    nmcli = lib.getExe' pkgs.networkmanager "nmcli";
    monitor = pkgs.writeShellScript "captive-portal-monitor" ''
      set -euo pipefail
      export LC_ALL=C

      in_portal=false
      update() {
        if [[ "$1" == portal ]]; then
          if ! "$in_portal"; then
            ${lib.getExe' pkgs.xdg-utils "xdg-open"} http://neverssl.com/ </dev/null &
          fi
          in_portal=true
        else
          in_portal=false
        fi
      }

      {
        # Also handle Wi-Fi that was already connected before Sway started.
        update "$(${nmcli} networking connectivity || true)"
        while IFS= read -r line; do
          case "$line" in
            "Connectivity is now "*)
              update "$(${nmcli} networking connectivity || true)"
              ;;
          esac
        done
      } < <(${nmcli} --colors no monitor)
    '';
  in {
    Unit = {
      Description = "Open captive portal login in the default browser";
      PartOf = ["sway-session.target"];
      ConditionEnvironment = "WAYLAND_DISPLAY";
    };
    Service = {
      ExecStart = "${monitor}";
      Restart = "always";
      RestartSec = 5;
    };
    Install.WantedBy = ["sway-session.target"];
  };
}
