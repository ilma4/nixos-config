{
  config,
  lib,
  osConfig,
  pkgs,
  ...
}: let
  modelsDirectory = "${config.home.homeDirectory}/models";
  homebrewPrefix = osConfig.homebrew.prefix or (lib.removeSuffix "/bin" osConfig.homebrew.brewPrefix);
  tailscale = lib.getExe' osConfig.services.tailscale.package "tailscale";
  port = "8080";
  tailscaleBackend = "127.0.0.1:18080";
  allowedHostArgs = lib.concatMap (host: ["--allowed-host" host]) ["quicksilver" "quicksilver.tail09544e.ts.net"];
  logDirectory = "${config.home.homeDirectory}/Library/Logs";
  idleProxy = pkgs.rustPlatform.buildRustPackage {
    pname = "splash-idle-proxy";
    version = "1.0.0";
    src = ./splash-idle-proxy;
    cargoLock.lockFile = ./splash-idle-proxy/Cargo.lock;
  };
in {
  # Only the proxy stays resident in the login session. It starts Splash on
  # demand on a private Unix socket and stops the whole engine when idle.
  launchd.agents.splash = {
    enable = true;
    config = {
      ProgramArguments = [
        "${idleProxy}/bin/splash-idle-proxy"
        "--listen"
        "127.0.0.1:${port}"
        "--proxy-protocol-listen"
        tailscaleBackend
        "--idle"
        "600"
        # Access and wake events go to splash.log via launchd's stderr capture.
        "--log-requests"
      ] ++ allowedHostArgs ++ [
        "--"
        "${homebrewPrefix}/bin/splash"
        "serve"
        "--model"
        "unsloth/Muse-Glimmer-1.5-30B-GGUF:UD-Q4_K_XL"
        "--model-dir"
        "${modelsDirectory}/Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf"
        "--draft-model"
        "${modelsDirectory}/Muse-Glimmer-1.5-30B-INT4-assistant"
        "--language-only"
        "--offline"
      ] ++ allowedHostArgs ++ [
        # No --max-memory: auto already gives the M3 Max (64 GiB unified)
        # a 50.8 GiB hard budget, per the live /status memory_plan. Fixed
        # runtime (target + draft weights, ANE FFN, reserves) is 18.3 GiB
        # and four bf16 KV caches at 131072 tokens are 6.5 GiB (13 full-
        # attention layers x 2 KV heads x 128 dim), totalling ~24.8 GiB,
        # leaving ~26 GiB of KV-pool headroom. Pinning a lower cap would
        # only shrink that pool.
        "--kv-format"
        "bf16"
        "--max-context"
        "131072"
        "--max-concurrent-requests"
        "4"
        "--persistent-cache"
        "--max-cache-disk"
        "32G"
        "--idle-release"
        "off"
        "--served-model-name"
        "Muse-Glimmer-1.5"
        "--announce-served-name"
      ];
      RunAtLoad = true;
      KeepAlive = true;
      ThrottleInterval = 30;
      StandardOutPath = "${logDirectory}/splash.log";
      StandardErrorPath = "${logDirectory}/splash.log";
    };
  };

  # Quicksilver's userspace tailscaled has no local Tailscale interface to bind.
  # Use foreground Serve so launchd owns the forwarder's lifetime as well.
  # Only the separate loopback listener accepts client addresses from Serve.
  launchd.agents.splash-tailscale = {
    enable = true;
    config = {
      ProgramArguments = [
        tailscale
        "serve"
        "--tcp=${port}"
        "--proxy-protocol=2"
        "tcp://${tailscaleBackend}"
      ];
      RunAtLoad = true;
      KeepAlive = true;
      ThrottleInterval = 30;
      StandardOutPath = "${logDirectory}/splash-tailscale.log";
      StandardErrorPath = "${logDirectory}/splash-tailscale.log";
    };
  };
}
