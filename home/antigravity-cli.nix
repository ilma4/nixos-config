{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.i4.antigravity-cli;
  isLinux = pkgs.stdenv.hostPlatform.isLinux;
  homeDirectory = config.home.homeDirectory;
  # The upstream binary is dynamically linked against the system glibc
  # (interpreter /lib64/ld-linux-x86-64.so.2), which does not exist on NixOS,
  # so on Linux it can only run inside an FHS environment. Keep the raw
  # binary in a directory that is not on PATH: the FHS wrapper installed via
  # home.packages is then the only `agy` reachable, instead of a broken raw
  # binary in ~/.local/bin shadowing it (sessionPath prepends ~/.local/bin
  # ahead of the profile). On other platforms the native default is used.
  installDir =
    if isLinux
    then "${homeDirectory}/.local/share/antigravity-cli/bin"
    else "${homeDirectory}/.local/bin";
  agyBinary = "${installDir}/agy";

  # FHS environment for agy only; nothing global. buildFHSEnv already
  # provides glibc (plus coreutils, tar, ...); curl is added in case the
  # updater shells out to it.
  agyFhs = pkgs.buildFHSEnv {
    name = "agy";
    targetPkgs = pkgs: [pkgs.curl];
    runScript = agyBinary;
  };

  agyExe =
    if isLinux
    then lib.getExe agyFhs
    else agyBinary;

  updateScript = pkgs.writeShellScriptBin "i4-update-antigravity-cli" ''
    set -euo pipefail

    export HOME=${lib.escapeShellArg homeDirectory}
    export PATH="${config.home.profileDirectory}/bin:${homeDirectory}/.local/bin:''${PATH:-}:/usr/bin:/bin"

    if [[ ! -x ${lib.escapeShellArg agyBinary} ]]; then
      # Native installer. Its trailing `agy install` handoff cannot run the
      # raw glibc binary on NixOS (absorbed by the script itself), and is not
      # needed: PATH is managed by Home Manager and the FHS wrapper is
      # installed via home.packages.
      curl -fsSL https://antigravity.google/cli/install.sh | ${lib.getExe pkgs.bash} -s -- --dir ${lib.escapeShellArg installDir}
    else
      ${lib.escapeShellArg agyExe} update
    fi

    # Fail the timer if the (possibly just installed/updated) binary does
    # not run through the wrapper.
    ${lib.escapeShellArg agyExe} --version
  '';
in {
  options.i4.antigravity-cli.enable = lib.mkEnableOption "Antigravity CLI (agy)";

  config = lib.mkIf cfg.enable {
    home.packages =
      [updateScript]
      ++ lib.optional isLinux agyFhs;

    systemd.user.services.antigravity-cli-update.Service = {
      Type = "oneshot";
      ExecStart = lib.getExe updateScript;
    };

    systemd.user.timers.antigravity-cli-update = {
      Timer = {
        OnStartupSec = "1s";
        OnCalendar = "*-*-* 04:00:00";
        Persistent = true;
      };
      Install.WantedBy = ["timers.target"];
    };

    launchd.agents.antigravity-cli-update = {
      enable = true;
      config = {
        ProgramArguments = [(lib.getExe updateScript)];
        RunAtLoad = true;
        StartCalendarInterval = [
          {
            Hour = 4;
            Minute = 0;
          }
        ];
      };
    };
  };
}
