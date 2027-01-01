{constants, lib, ...}: {
  networking.hostName = "nas";

  # Do not let dhcpcd manage virtual interfaces.
  networking.dhcpcd.allowInterfaces = ["enp2s0"];

  networking.nameservers = ["192.168.1.200" "1.1.1.1" "8.8.8.8"];

  # Do not trust the whole interface. Podman forwards HTTP(S) separately.
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [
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
