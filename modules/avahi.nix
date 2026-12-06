{
  config,
  lib,
  myLib,
  ...
}: let
  cfg = config.i4.avahi;
in {
  options.i4.avahi = {
    enable = lib.mkEnableOption "Avahi service for .local domain resolution";
  };

  config = lib.mkIf cfg.enable (myLib.unifiedModules.enableForConfigurations ["isNixos"] {
    # Make the machine available at hostname.local.
    services.avahi = {
      openFirewall = true;
      enable = true;
      nssmdns4 = true;
      nssmdns6 = true;
      settings = {
        server.use-ipv6 = true;
        publish = {
          disable-publishing = false;
          publish-domain = true;
          publish-addresses = true;
        };
        reflector.enable-reflector = true;
      };
    };
  });
}
