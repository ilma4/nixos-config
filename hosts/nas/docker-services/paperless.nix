{config, pkgs, ...}: let
  paperlessSecretKey = "paperless/secret_key";
  paperlessApiToken = "paperless/api_token";
  valkey-version = "9-alpine";
  paperless-version = "3.6.2";
  paperless-gpt-version = "v0.31.0";
  tika-version = "3.3.1.0";
  gotenberg-version = "8.38";
  llamaProxyPort = 18080;
  llamaProxyPython = pkgs.python3.withPackages (ps: [ps.zeroconf]);
in {
  # Containers
  dockerCompose.paperless = {
    composeText = ''
    name: paperless-ngx
    services:
      broker:
        image: docker.io/valkey/valkey:${valkey-version}
        restart: unless-stopped
        volumes:
          - valkeydata:/data
      webserver:
        image: ghcr.io/paperless-ngx/paperless-ngx:${paperless-version}
        restart: unless-stopped
        container_name: paperless
        labels:
          - "traefik.enable=true"
          - "traefik.http.routers.paperless.rule=Host(`paperless.ilma4.home.arpa`)"
          - "traefik.http.routers.paperless.entrypoints=websecure"
          - "traefik.http.routers.paperless.tls=true"
          - "traefik.docker.network=reverse_proxy"
          - "traefik.http.services.paperless.loadbalancer.server.port=8000"
        depends_on:
          - broker
          - gotenberg
          - tika
        expose:
          - "8000"
        networks:
          default:
          reverse_proxy:

        volumes:
          - /srv/paperless-ngx/data:/usr/src/paperless/data
          - /srv/paperless-ngx/media:/usr/src/paperless/media
          - /srv/paperless-ngx/export:/usr/src/paperless/export
          - /srv/paperless-ngx/consume:/usr/src/paperless/consume
        env_file:
          - ${config.sops.templates."paperless.env".path}
        environment:
          PAPERLESS_OCR_LANGUAGES: "eng deu rus"
          PAPERLESS_THREADS_PER_WORKER: "2"

          PAPERLESS_REDIS: redis://broker:6379
          PAPERLESS_TIKA_ENABLED: 1
          PAPERLESS_TIKA_GOTENBERG_ENDPOINT: http://gotenberg:3000
          PAPERLESS_TIKA_ENDPOINT: http://tika:9998

          PAPERLESS_URL: "https://paperless.ilma4.home.arpa"
          # paperless-gpt calls the API via the internal compose DNS name
          # (PAPERLESS_BASE_URL=http://webserver:8000). Since 3.5.0,
          # PAPERLESS_URL alone restricts ALLOWED_HOSTS to that hostname
          # plus loopback, so allow the internal name explicitly.
          PAPERLESS_ALLOWED_HOSTS: "webserver"
          PAPERLESS_USE_X_FORWARD_PORT: "true"
          PAPERLESS_USE_X_FORWARD_HOST: "true"
          PAPERLESS_PROXY_SSL_HEADER: '["HTTP_X_FORWARDED_PROTO", "https"]'
          PAPERLESS_OCR_ROTATE_PAGES: "true"

          PAPERLESS_AI_ENABLED: "true"
          PAPERLESS_AI_LLM_BACKEND: "openai-like"
          PAPERLESS_AI_LLM_ENDPOINT: "http://10.20.0.1:${toString llamaProxyPort}/v1"
          PAPERLESS_AI_LLM_MODEL: "paperless-ngx"
          # The OpenAI client requires a key; this private llama.cpp server has no auth.
          PAPERLESS_AI_LLM_API_KEY: "unused"
          # Allow time for on-demand model loading and CPU/GPU inference.
          PAPERLESS_AI_LLM_REQUEST_TIMEOUT: "600"
          # Keep embeddings on the NAS.
          PAPERLESS_AI_LLM_EMBEDDING_BACKEND: "huggingface"
          PAPERLESS_AI_LLM_EMBEDDING_MODEL: "intfloat/multilingual-e5-small"
          # Stay below the embedding model's 512-token input limit.
          PAPERLESS_AI_LLM_EMBEDDING_CHUNK_SIZE: "384"
      paperless-gpt:
        image: docker.io/icereed/paperless-gpt:${paperless-gpt-version}
        restart: unless-stopped
        depends_on:
          - webserver
        labels:
          - "traefik.enable=true"
          - "traefik.http.routers.paperless-gpt.rule=Host(`paperless-gpt.ilma4.home.arpa`)"
          - "traefik.http.routers.paperless-gpt.entrypoints=websecure"
          - "traefik.http.routers.paperless-gpt.tls=true"
          - "traefik.docker.network=reverse_proxy"
          - "traefik.http.services.paperless-gpt.loadbalancer.server.port=8080"
        expose:
          - "8080"
        networks:
          default:
          reverse_proxy:
        volumes:
          - /srv/paperless-gpt/prompts:/app/prompts
          - /srv/paperless-gpt/config:/app/config
          - /srv/paperless-gpt/db:/app/db
        env_file:
          - ${config.sops.templates."paperless-gpt.env".path}
        environment:
          PAPERLESS_BASE_URL: "http://webserver:8000"
          PAPERLESS_PUBLIC_URL: "https://paperless.ilma4.home.arpa"
          LLM_PROVIDER: "openai"
          LLM_MODEL: "paperless-ngx"
          OPENAI_BASE_URL: "http://10.20.0.1:${toString llamaProxyPort}/v1"
          OPENAI_API_KEY: "unused"
          OCR_PROVIDER: "llm"
          VISION_LLM_PROVIDER: "openai"
          VISION_LLM_MODEL: "paperless-ngx"
          OCR_PROCESS_MODE: "image"
          PUID: "10001"
          PGID: "10001"
      gotenberg:
        image: docker.io/gotenberg/gotenberg:${gotenberg-version}
        restart: unless-stopped
        # The gotenberg chromium route is used to convert .eml files. We do not
        # want to allow external content like tracking pixels or even javascript.
        # The allow-list is anchored so it only matches file:///tmp/ URLs at the
        # start of the URL (unanchored entries are flagged by gotenberg since 8.37).
        command:
          - "gotenberg"
          - "--chromium-disable-javascript=true"
          - "--chromium-allow-list=^file:///tmp/"
      tika:
        image: docker.io/apache/tika:${tika-version}
        restart: unless-stopped
    volumes:
      data:
      media:
      valkeydata:

    networks:
      default:
      reverse_proxy:
        external: true
    '';
  };

  # Discover all Quicksilver mDNS addresses and try each reachable interface.
  systemd.sockets.paperless-llama = {
    wantedBy = ["sockets.target"];
    listenStreams = ["10.20.0.1:${toString llamaProxyPort}"];
    # The reverse_proxy bridge is created after sockets.target.
    socketConfig = {
      FreeBind = true;
      Accept = true;
    };
  };
  systemd.services."paperless-llama@" = {
    after = ["avahi-daemon.service"];
    wants = ["avahi-daemon.service"];
    serviceConfig = {
      ExecStart = "${llamaProxyPython}/bin/python3 ${./paperless-llama-proxy.py} DE-UNIT-1832.local 8080";
      StandardInput = "socket";
      StandardOutput = "inherit";
      StandardError = "journal";
      DynamicUser = true;
    };
  };

  sops.secrets.${paperlessSecretKey} = {};
  sops.secrets.${paperlessApiToken} = {};

  sops.templates."paperless-gpt.env" = {
    content = ''
      PAPERLESS_API_TOKEN=${config.sops.placeholder.${paperlessApiToken}}
    '';
    mode = "0400";
    owner = "root";
    group = "root";
    restartUnits = ["paperless.service"];
  };

  sops.templates."paperless.env" = {
    content = ''
      PAPERLESS_SECRET_KEY=${config.sops.placeholder.${paperlessSecretKey}}
    '';
    mode = "0400";
    owner = "root";
    group = "root";
    restartUnits = ["paperless.service"];
  };

  networking.firewall.allowedTCPPorts = [8000];
  networking.firewall.extraInputRules = ''
    ip saddr 10.20.0.0/24 ip daddr 10.20.0.1 tcp dport ${toString llamaProxyPort} accept
  '';

  systemd.tmpfiles.rules = [
    "d /srv/paperless-gpt 750 10001 10001 -"
    "d /srv/paperless-gpt/prompts 750 10001 10001 -"
    "d /srv/paperless-gpt/config 750 10001 10001 -"
    "d /srv/paperless-gpt/db 750 10001 10001 -"
    "d /srv/paperless-ngx 750 ilma4 1000 -"
    "d /srv/paperless-ngx/export 750 ilma4 1000 -"
    "d /srv/paperless-ngx/consume 750 ilma4 1000 -"
    "d /srv/paperless-ngx/data 750 1000 1000 -"
    "d /srv/paperless-ngx/media 750 1000 1000 -"
  ];
}
