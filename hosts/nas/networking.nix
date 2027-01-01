{
  config,
  constants,
  lib,
  ...
}: {
  imports = [./firewall.nix];
  networking.hostName = "nas";

  services.openssh.openFirewall = false;
  services.avahi.openFirewall = lib.mkForce false;
  i4.nasFirewall.lanTCP = [22];
  i4.nasFirewall.lanUDP = [5353];
  # IPv6 mDNS uses link-local sources, not just LAN ULA addresses.
  networking.firewall.extraInputRules = ''
    iifname "enp2s0" ip6 saddr fe80::/10 udp dport 5353 accept
  '';

  # Do not let dhcpcd manage virtual interfaces.
  networking.dhcpcd.allowInterfaces = ["enp2s0"];

  networking.nameservers = [constants.nas.pihole.host-ip "1.1.1.1" "8.8.8.8"];

  # Explicitly clear any routes persisted by tailscaled before the migration.
  services.tailscale.extraSetFlags = ["--advertise-routes="];

  # Tailnet split DNS answers locally, even if Pi-hole is offline. Keep the
  # zone local for AAAA and other non-A questions too; never forward them.
  services.dnsmasq = {
    enable = true;
    resolveLocalQueries = false;
    settings = {
      interface = config.services.tailscale.interfaceName;
      except-interface = "lo";
      bind-dynamic = true;
      no-hosts = true;
      no-resolv = true;
      local = "/ilma4.home.arpa/";
      address = "/ilma4.home.arpa/${constants.nas.tailscale-ip}";
    };
  };

  # Do not trust the whole interface. Podman forwards HTTP(S) separately.
  networking.firewall.interfaces.tailscale0.allowedUDPPorts = [53];
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [
    53 # Split DNS
    22 # SSH, including backups and deployments
    8080 # qBittorrent relay
    8123 # Home Assistant mobile clients
    constants.nas.matrix-tailscale-port
    constants.nas.immich-tailscale-port
  ];

  i4.avahi.enable = true;
  # Advertise the NAS on its LAN, without reflecting mDNS through VM and
  # container interfaces. Thread discovery uses OTBR's enp2s0 backbone.
  services.avahi.settings = {
    server.allow-interfaces = ["enp2s0"];
    reflector.enable-reflector = lib.mkForce false;
  };

  # Let Avahi manage its PID file under ProtectSystem=strict.
  # Remove once locked nixpkgs includes 4857abc1c946 (nixos/avahi: add /run/avahi-daemon to ReadWritePaths=).
  systemd.services.avahi-daemon.serviceConfig.ReadWritePaths = ["/run/avahi-daemon"];
}
