{constants, ...}: {
  imports = [../../modules/notifications.nix];

  i4.notifications.enable = true;
  services.ntfy-sh = {
    enable = true;
    settings = {
      base-url = constants.ntfy.base-url;
      listen-http = "0.0.0.0:${toString constants.ntfy.port}";
      behind-proxy = true;
      # Forward poll requests through ntfy.sh for instant iOS delivery.
      upstream-base-url = "https://ntfy.sh";
    };
  };
  i4.nasFirewall.proxyTCP = [constants.ntfy.port];
}
