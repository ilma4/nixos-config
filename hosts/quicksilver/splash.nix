{
  config,
  constants,
  lib,
  osConfig,
  pkgs,
  ...
}: let
  cfg = config.i4.splash;
  modelsDirectory = "${config.home.homeDirectory}/models";
  homebrewPrefix = osConfig.homebrew.prefix or (lib.removeSuffix "/bin" osConfig.homebrew.brewPrefix);
  tailscale = lib.getExe' osConfig.services.tailscale.package "tailscale";
  port = "8080";
  tailscaleBackend = "127.0.0.1:18080";
  allowedHostArgs = lib.concatMap (host: ["--allowed-host" host]) ["quicksilver" constants.quicksilver.tailscale-host];
  logDirectory = "${config.home.homeDirectory}/Library/Logs";
  idleProxy = pkgs.rustPlatform.buildRustPackage {
    pname = "splash-idle-proxy";
    version = "1.0.0";
    src = ./splash-idle-proxy;
    cargoLock.lockFile = ./splash-idle-proxy/Cargo.lock;
  };

  # Shared `splash serve` options, after the `serve` subcommand. Neither
  # mode sets `--host`/`--port` here: the proxy appends `--host unix:...`
  # itself, and the direct mode adds `--host 127.0.0.1 --port 8080` below.
  splashServeArgs = [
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
    # Never let Splash unload itself on idle: with the proxy, the proxy
    # stops the whole engine after 10 idle minutes; without it, Splash
    # stays resident.
    "--idle-release"
    "off"
    "--served-model-name"
    "Muse-Glimmer-1.5"
    "--announce-served-name"
  ];

  # Only the proxy stays resident in the login session. It starts Splash on
  # demand on a private Unix socket and stops the whole engine when idle.
  proxyProgramArguments = [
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
  ] ++ splashServeArgs;

  # Without the proxy, Splash serves directly on loopback and launchd
  # keeps it resident.
  directProgramArguments = [
    "${homebrewPrefix}/bin/splash"
    "serve"
    "--host"
    "127.0.0.1"
    "--port"
    port
  ] ++ splashServeArgs;

  # Quicksilver's userspace tailscaled has no local Tailscale interface to bind.
  # Use foreground Serve so launchd owns the forwarder's lifetime as well.
  # With the proxy, Serve forwards to the proxy's PROXY v2 listener; without
  # it, Serve forwards straight to Splash's loopback listener.
  tailscaleProgramArguments =
    if cfg.idle-unload
    then [
      tailscale
      "serve"
      "--tcp=${port}"
      "--proxy-protocol=2"
      "tcp://${tailscaleBackend}"
    ]
    else [
      tailscale
      "serve"
      "--tcp=${port}"
      "tcp://127.0.0.1:${port}"
    ];
in {
  options.i4.splash.idle-unload = lib.mkOption {
    type = lib.types.bool;
    default = true;
    description = ''
      Unload Splash when idle.

      When enabled, the splash-idle-proxy starts Splash on demand and
      stops the whole engine after 10 minutes without active requests.
      When disabled, the idle proxy is not used: Splash runs directly on
      loopback, stays resident, and `--idle-release off` keeps its
      weights loaded.
    '';
  };

  config = {
    launchd.agents.splash = {
      enable = true;
      config = {
        ProgramArguments = if cfg.idle-unload then proxyProgramArguments else directProgramArguments;
        RunAtLoad = true;
        KeepAlive = true;
        ThrottleInterval = 30;
        StandardOutPath = "${logDirectory}/splash.log";
        StandardErrorPath = "${logDirectory}/splash.log";
      };
    };

    launchd.agents.splash-tailscale = {
      enable = true;
      config = {
        ProgramArguments = tailscaleProgramArguments;
        RunAtLoad = true;
        KeepAlive = true;
        ThrottleInterval = 30;
        StandardOutPath = "${logDirectory}/splash-tailscale.log";
        StandardErrorPath = "${logDirectory}/splash-tailscale.log";
      };
    };
  };
}
