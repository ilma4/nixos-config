{
  config,
  lib,
  pkgs,
  inputs,
  ...
}: let
  cfg = config.i4.launchd-agents;
  gitPackage = import ../lib/git-package.nix {inherit pkgs inputs;};
  logDir = "${config.users.users.${config.system.primaryUser}.home}/Library/Logs";
in {
  options.i4.launchd-agents = {
    enable = lib.mkEnableOption "Enable launchd agents";
    enableObsidianAutoCommit = lib.mkEnableOption "automatically commit the primary user's Obsidian vault";
  };

  config = lib.mkIf cfg.enable {
    /*
    launchd.user.agents.nixos-config-monthly-update = {
      path = [
        pkgs.coreutils
        pkgs.jujutsu
        pkgs.bun
        (pkgs.python3.withPackages (ps: [ps.pyyaml]))
        gitPackage
        config.nix.package
      ];
      script = builtins.readFile ../utils/monthly-update.sh;
      serviceConfig = {
        RunAtLoad = true;
        # Hourly calendar checks also catch up on wake; the script records
        # successful months and retries failures without waiting a month.
        StartCalendarInterval = [
          {
            Minute = 0;
          }
        ];
        ProcessType = "Background";
        StandardOutPath = "${logDir}/nixos-config-monthly-update.log";
        StandardErrorPath = "${logDir}/nixos-config-monthly-update.log";
      };
    };
    */

    /*
    launchd.user.agents.podman-machine-autostart = {
      path = [pkgs.podman];
      serviceConfig = {
        ProgramArguments = ["${lib.getExe pkgs.bash}" "-c" "set -euo pipefail; podman machine start"];
        RunAtLoad = true;
        AbandonProcessGroup = true; # required to keep podman machine process running
        StandardOutPath = "/tmp/podman-machine-start.log";
        StandardErrorPath = "/tmp/podman-machine-start.log.err";
      };
    };
    */

    launchd.user.agents.obsidian-auto-commit = lib.mkIf cfg.enableObsidianAutoCommit {
      path = [pkgs.coreutils gitPackage];
      serviceConfig = {
        ProgramArguments = [
          "${lib.getExe pkgs.bash}"
          "-c"
          ''
            set -euo pipefail

            echo "$(date): Starting Obsidian auto-commit"

            if [ ! -d ~/Obsidian ]; then
              echo "$(date): ~/Obsidian directory not found, exiting"
              exit 0
            fi

            cd ~/Obsidian

            if [ ! -d .git ]; then
              echo "$(date): Not a git repository, exiting"
              exit 0
            fi

            # Calculate yesterday's date
            YESTERDAY=$(date -d 'yesterday' '+%Y-%m-%d' 2>/dev/null || date -v-1d '+%Y-%m-%d' 2>/dev/null || date -r $(($(date +%s) - 86400)) '+%Y-%m-%d')

            echo "$(date): Adding all changes to git"
            git add .

            # Check if there are any changes to commit
            if git diff --cached --quiet; then
              echo "$(date): No changes to commit"
              exit 0
            fi

            echo "$(date): Committing with message: $YESTERDAY"
            git commit -m "$YESTERDAY"

            echo "$(date): Auto-commit completed successfully"
          ''
        ];
        StartCalendarInterval = [
          {
            Hour = 4;
            Minute = 0;
          }
        ];
        StandardOutPath = "${logDir}/obsidian-auto-commit.log";
        StandardErrorPath = "${logDir}/obsidian-auto-commit.log";
      };
    };
  };
}
