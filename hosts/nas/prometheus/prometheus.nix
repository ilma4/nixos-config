{
  config,
  constants,
  lib,
  myLib,
  pkgs,
  ...
}: let
  port = "9090";
  ntfyWebhookUrl = "${constants.ntfy.local-base-url}/${constants.ntfy.topic}?template=alertmanager";
in let
  alertmanagerUidGid = "${toString config.users.users.alertmanager.uid}:${toString config.users.groups.alertmanager.gid}";
  zulipWebhookSecret = "zulip-alertmanager-webhook-url";
  # The bot can only be created after the first Zulip startup.
  zulipWebhookEnabled =
    builtins.hasAttr zulipWebhookSecret
    (myLib.yaml.fromYaml (builtins.readFile config.sops.defaultSopsFile));
  zulipWebhookPath = "/run/secrets/zulip-webhook-url";
  alertmanagerConfig = pkgs.writeText "alertmanager.yml" ''
    route:
      receiver: ntfy
      group_by:
        - alertname
        - host
        - repo
        - job
      group_wait: 30s
      group_interval: 5m
      repeat_interval: 12h

    receivers:
      - name: ntfy
        webhook_configs:
          - url: "${ntfyWebhookUrl}"
            send_resolved: true
    ${lib.optionalString zulipWebhookEnabled (lib.concatLines [
      "      - url_file: ${zulipWebhookPath}"
      "        send_resolved: true"
      "        http_config:"
      "          follow_redirects: false"
      "          tls_config:"
      "            ca_file: /etc/alertmanager/traefik-certs/wildcard-ec.crt"
    ])}
  '';
  prometheusCompose = ''
    services:
      prometheus:
        image: prom/prometheus:v3
        user: "${toString config.users.users.prometheus.uid}:${toString config.users.groups.prometheus.gid}"
        container_name: prometheus
        volumes:
          - "''${CONFIG_FILE}:/etc/prometheus/prometheus.yml:ro"
          - "''${ALERTS_FILE}:/etc/prometheus/alerts.yml:ro"
          - "/srv/prometheus/data:/prometheus"

        network_mode: host

        labels:
          - "traefik.enable=true"
          - "traefik.http.routers.prometheus.rule=Host(`prometheus.ilma4.home.arpa`)"
          - "traefik.http.routers.prometheus.entrypoints=websecure"
          - "traefik.http.routers.prometheus.tls=true"
          - "traefik.http.services.prometheus.loadbalancer.server.port=${port}"

        restart: unless-stopped
  '';
  alertmanagerCompose = ''
    services:
      alertmanager:
        image: prom/alertmanager:latest
        user: "${alertmanagerUidGid}"
        container_name: alertmanager
        volumes:
          - "${alertmanagerConfig}:/etc/alertmanager/alertmanager.yml:ro"
          - "/srv/alertmanager:/alertmanager"
    ${lib.optionalString zulipWebhookEnabled (lib.concatLines [
      "      - \"${config.sops.secrets.${zulipWebhookSecret}.path}:${zulipWebhookPath}:ro\""
      "      - \"${constants.nas.traefik-certs-dir}:/etc/alertmanager/traefik-certs:ro\""
      "    extra_hosts:"
      "      - \"${constants.nas.zulip-host}:127.0.0.1\""
    ])}
        command:
          - "--config.file=/etc/alertmanager/alertmanager.yml"
          - "--storage.path=/alertmanager"
          - "--web.listen-address=127.0.0.1:9093"
          - "--cluster.listen-address="
        network_mode: host
        restart: unless-stopped
  '';
in {
  sops.secrets = lib.mkIf zulipWebhookEnabled {
    ${zulipWebhookSecret} = {
      owner = config.users.users.alertmanager.name;
      mode = "0400";
      restartUnits = ["alertmanager.service"];
    };
  };

  systemd.services.alertmanager = lib.mkIf zulipWebhookEnabled {
    after = ["traefik-reverse-proxy-pki.service"];
    wants = ["traefik-reverse-proxy-pki.service"];
  };

  services.prometheus.exporters.snmp = {
    enable = true;
    listenAddress = "127.0.0.1";
    # Use the default modules and auths shipped with this exporter version.
    configurationPath = pkgs.runCommand "snmp.yml" {} ''
      cp ${pkgs.prometheus-snmp-exporter.src}/snmp.yml $out
    '';
  };

  services.prometheus.pushgateway = {
    enable = true;
    persistMetrics = true;
    extraFlags = [
      "--web.listen-address=127.0.0.1:9091"
    ];
  };

  users.users.alertmanager = {
    isSystemUser = true;
    uid = 806;
    group = config.users.groups.alertmanager.name;
  };
  users.groups.alertmanager = {
    gid = config.users.users.alertmanager.uid;
  };

  users.users.prometheus = {
    isSystemUser = true;
    uid = 802;
    group = config.users.groups.prometheus.name;
  };
  users.groups.prometheus = {
    gid = config.users.users.prometheus.uid;
  };

  systemd.tmpfiles.rules = [
    "d /srv/alertmanager 0700 ${config.users.users.alertmanager.name} ${config.users.groups.alertmanager.name} -"
    "d /srv/prometheus 0700 ${config.users.users.prometheus.name} ${config.users.groups.prometheus.name} -"
    "d /srv/prometheus/config 0700 ${config.users.users.prometheus.name} ${config.users.groups.prometheus.name} -"
    "d /srv/prometheus/data 0700 ${config.users.users.prometheus.name} ${config.users.groups.prometheus.name} -"
  ];

  dockerCompose.alertmanager = {
    composeText = alertmanagerCompose;
  };

  dockerCompose.prometheus = {
    composeText = prometheusCompose;
    environment = {
      ALERTS_FILE = "${./alerts.yml}";
      CONFIG_FILE = "${./config.yml}";
    };
  };

  networking.firewall.allowedTCPPorts = [
    (lib.toIntBase10 port)
  ];
}
