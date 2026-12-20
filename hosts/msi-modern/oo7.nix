{
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: let
  busctl = "${lib.getExe' pkgs.systemd "busctl"} --user --timeout=5s";
  unlockLoginKeyring = pkgs.writeShellScript "oo7-unlock-login" ''
    set -euo pipefail

    # The user manager can retain the environment after Sway exits.
    [[ -S "''${SWAYSOCK:-}" ]] || exit 0
    locked=$(${busctl} get-property org.freedesktop.secrets \
      /org/freedesktop/secrets/collection/login org.freedesktop.Secret.Collection Locked)
    [[ "$locked" == "b true" ]] || exit 0

    # Make sure the dialog backend is available before oo7 creates its prompt.
    ${busctl} call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus \
      StartServiceByName su org.gnome.keyring.SystemPrompter 0 >/dev/null
    exec ${lib.getExe' pkgs.oo7 "oo7-cli"} unlock --collection login
  '';
in {
  services.oo7.enable = true;
  services.gnome.gnome-keyring.enable = false;
  # GCR 3 supplies the graphical prompter, not a second keyring daemon.
  services.dbus.packages = [pkgs.gcr_3];

  # Keep the oo7 version already used with this host's keyring.
  nixpkgs.overlays = [
    (_: _: {inherit (pkgs-unstable) oo7 oo7-pam oo7-portal oo7-server;})
  ];

  # Keep the packaged service sandboxed without a privileged wrapper.
  security.wrappers.oo7-daemon.enable = false;
  systemd.user.services.oo7-daemon.serviceConfig = {
    ExecStart = ["" "${pkgs.oo7-server}/libexec/oo7-daemon"];
    MemorySwapMax = 0;
  };
  systemd.user.services.oo7-unlock-login = {
    description = "Prompt to unlock the oo7 login keyring in Sway";
    wantedBy = ["sway-session.target" "oo7-daemon.service"];
    partOf = ["sway-session.target" "oo7-daemon.service"];
    after = ["oo7-daemon.service"];
    unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
    # Don't hold up activation while the dialog waits for the user.
    serviceConfig = {
      Type = "exec";
      ExecStart = unlockLoginKeyring;
    };
  };

  xdg.portal.config.sway."org.freedesktop.impl.portal.Secret" = "oo7-portal";
}
