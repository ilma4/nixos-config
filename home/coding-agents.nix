{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.i4.coding-agents;
  npmPrefix = "${config.home.homeDirectory}/.local";
  # Both the managed shim and version launcher use /bin/bash. The bundled
  # Linux executable also needs the standard glibc loader.
  junieBash =
    if pkgs.stdenv.hostPlatform.isLinux
    then
      pkgs.buildFHSEnv {
        name = "junie-bash";
        runScript = lib.getExe pkgs.bash;
        targetPkgs = p: [p.curl p.unzip p.zlib];
      }
    else pkgs.bash;
  junie = pkgs.writeShellScriptBin "junie" ''
    set -euo pipefail
    exec ${lib.getExe junieBash} "$HOME/.local/bin/junie" "$@"
  '';

  mkUpdater = name: script:
    pkgs.writeShellScriptBin "i4-update-${name}" ''
      set -euo pipefail

      export HOME=${lib.escapeShellArg config.home.homeDirectory}
      export PATH="${npmPrefix}/bin:${config.home.profileDirectory}/bin:''${PATH:-}:/usr/bin:/bin"
      ${script}
    '';

  updateJunie = mkUpdater "junie" ''
    if [[ ! -e "$HOME/.local/share/junie/current" || ! -x ${npmPrefix}/bin/junie ]]; then
      curl -fsSL https://junie.jetbrains.com/install.sh | ${lib.getExe junieBash}
    else
      ${lib.getExe junie} update
    fi

    # The managed launcher applies an update on its next invocation.
    ${lib.getExe junie} --version --skip-update-check
    if [[ -f "$HOME/.local/share/junie/updates/pending-update.json" ]]; then
      echo "Junie update is still pending; keeping installed versions" >&2
      exit 1
    fi

    junie_versions=$(cd -P "$HOME/.local/share/junie/versions" && pwd -P)
    current_junie=$(cd -P "$HOME/.local/share/junie/current" && pwd -P)
    if [[ "$(dirname "$current_junie")" != "$junie_versions" ]]; then
      echo "Junie current version is outside $junie_versions" >&2
      exit 1
    fi

    for version in "$junie_versions"/*; do
      [[ -d "$version" && ! -L "$version" ]] || continue
      [[ "$version" == "$current_junie" ]] || rm -rf -- "$version"
    done
  '';

  updateClaude = mkUpdater "claude" ''
    if [[ ! -d "$HOME/.local/share/claude/versions" || ! -x ${npmPrefix}/bin/claude ]]; then
      curl -fsSL https://claude.ai/install.sh | ${lib.getExe pkgs.bash}
    else
      claude update
    fi

    claude_versions=$(cd -P "$HOME/.local/share/claude/versions" && pwd -P)
    claude_target=$(readlink "${npmPrefix}/bin/claude")
    if [[ "$claude_target" != /* ]]; then
      claude_target="${npmPrefix}/bin/$claude_target"
    fi
    current_claude_dir=$(cd -P "$(dirname "$claude_target")" && pwd -P)
    if [[ "$current_claude_dir" != "$claude_versions" || ! -x "$claude_target" || -L "$claude_target" ]]; then
      echo "Claude launcher does not point to an installed version" >&2
      exit 1
    fi
    current_claude="$claude_versions/$(basename "$claude_target")"

    for version in "$claude_versions"/*; do
      [[ -f "$version" && ! -L "$version" ]] || continue
      [[ "$version" == "$current_claude" ]] || rm -f -- "$version"
    done
  '';
  updaters = {
    junie-update = updateJunie;
    claude-update = updateClaude;
  };
in {
  options.i4.coding-agents.enable = lib.mkEnableOption "coding agents";

  config = lib.mkIf cfg.enable {
    # Put the wrapper ahead of the upstream launcher in ~/.local/bin.
    home.sessionPath = lib.mkBefore ["${junie}/bin"];

    home.packages = builtins.attrValues updaters;

    systemd.user.services =
      lib.mapAttrs (_: updater: {
        Service = {
          Type = "oneshot";
          ExecStart = lib.getExe updater;
        };
      })
      updaters;

    systemd.user.timers =
      lib.mapAttrs (_: _: {
        Timer = {
          OnStartupSec = "1s";
          OnCalendar = "*-*-* 04:00:00";
          Persistent = true;
        };
        Install.WantedBy = ["timers.target"];
      })
      updaters;

    launchd.agents =
      lib.mapAttrs (_: updater: {
        enable = true;
        config = {
          ProgramArguments = [(lib.getExe updater)];
          RunAtLoad = true;
          StartCalendarInterval = [
            {
              Hour = 4;
              Minute = 0;
            }
          ];
        };
      })
      updaters;
  };
}
