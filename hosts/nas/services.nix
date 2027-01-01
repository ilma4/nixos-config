{...}: {
  imports = [
    ./qbittorrent-amneziavpn.nix
    ./openclaw.nix
    ./mail-archive.nix
    ./obsidian-livesync.nix

    ./docker-services/home-assistant.nix
    ./mqtt.nix

    ./docker-services/actual-budget.nix
    ./docker-services/paperless.nix
    ./docker-services/immich/immich.nix
    ./docker-services/tuwunel.nix

    ./docker-services/grafana.nix
    ./docker-services/node-exporter.nix

    ./docker-services/traefik.nix
    ./docker-services/error-page.nix

    ./docker-services/mallard.nix
    ./rsshub.nix

    ./dashboard.nix
    ./prometheus/prometheus.nix
    ./docker-services/pihole.nix
  ];

  i4.dockerComposeEnable = true;
  services.prometheus.node-exporter-docker.enable = true;
}
