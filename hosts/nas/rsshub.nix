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

  i4.nasFirewall.proxyTCP = [constants.nas.rsshub.port];
}
