{constants, ...}: {
  services.rsshub = {
    enable = true;

    # Cache in a local Redis instance (services.redis.servers.rsshub,
    # created by default via redis.createLocally).
    redis.enable = true;

    settings = {
      PORT = constants.nas.rsshub.port;
      # Listen on all addresses so Traefik can reach it via the
      # reverse-proxy gateway. Do not open the firewall directly:
      # it is only exposed via Traefik at constants.nas.rsshub.host.
      LISTEN_INADDR_ANY = true;
    };
  };

  # The host firewall drops new input on ports not in allowedTCPPorts,
  # so Traefik (10.20.0.2) reaching RSSHub via the reverse-proxy gateway
  # (10.20.0.1) would be dropped. Allow only loopback and Traefik on the
  # RSSHub port and drop it everywhere else — RSSHub stays Traefik-only
  # and is not exposed directly on the LAN.
  networking.firewall.allowedTCPPorts = [constants.nas.rsshub.port];
  networking.nftables.tables.rsshub-proxy-only = {
    family = "inet";
    content = ''
      chain input {
        type filter hook input priority -10; policy accept;
        iifname "lo" tcp dport ${toString constants.nas.rsshub.port} accept
        ip saddr ${constants.nas.traefik-ip} tcp dport ${toString constants.nas.rsshub.port} accept
        tcp dport ${toString constants.nas.rsshub.port} drop
      }
    '';
  };
}
