{pkgs, pkgs-unstable, ...}: {
  services.oo7.enable = true;
  services.gnome.gnome-keyring.enable = false;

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

  xdg.portal.config.sway."org.freedesktop.impl.portal.Secret" = "oo7-portal";
}
