{
  config,
  lib,
  myLib,
  pkgs,
  ...
}: let
  inherit
    (lib)
    escapeShellArg
    escapeShellArgs
    getExe
    mapAttrsToList
    mkEnableOption
    mkIf
    mkMerge
    mkOption
    types
    ;

  cfg = config.i4.backup;

  repoType = types.submodule {
    options = {
      location = mkOption {
        type = types.singleLineStr;
        description = "Restic repository location.";
      };
      requiredMount = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "Linux mount to verify before initializing an independent copy destination.";
      };
      passwordFile = mkOption {
        type = types.singleLineStr;
        description = "Path to the current repository password file.";
      };
      oldPasswordFile = mkOption {
        type = types.nullOr types.singleLineStr;
        default = null;
        description = "Path to the previous password file used for key rotation.";
      };
      extraResticArgs = mkOption {
        type = types.listOf types.str;
        default = [];
        apply = args: ["--compression" "max" "--retry-lock" "10m"] ++ args;
        description = "Extra global restic arguments added before the command. Compression defaults to `max`; a later `--compression` argument overrides it.";
      };
    };
  };

  translateRepo = repo: {
    inherit (repo) location passwordFile oldPasswordFile requiredMount;
    extraArgs = repo.extraResticArgs;
  };

  remoteRepos = mapAttrsToList (_: repo: repo) cfg.remoteRepos;
  allRepos = [cfg.localRepo] ++ remoteRepos;

  runBackupConfigFile = pkgs.writeText "i4-backup-run-backup.json" (builtins.toJSON {
    inherit (cfg) independentCopies;
    localRepo = translateRepo cfg.localRepo;
    remoteRepos = mapAttrsToList (name: repo: translateRepo repo // {inherit name;}) cfg.remoteRepos;
    createSnapshots = cfg.createSnapshots;
    paths = cfg.paths;
    excludes = cfg.excludes;
    keepWithin = cfg.keepWithin;
    statusMetrics = cfg.statusMetrics;
  });

  rotateKeysConfigFile = pkgs.writeText "i4-backup-rotate-keys.json" (builtins.toJSON (
    map translateRepo (
      if cfg.independentCopies
      then [cfg.localRepo]
      else allRepos
    )
  ));

  initReposConfigFile = pkgs.writeText "i4-backup-init-repos.json" (builtins.toJSON (
    map translateRepo allRepos
  ));

  backupSource = lib.sourceFilesBySuffices ./. [".py"];
  backupScript = pkgs.writeShellScriptBin "i4-backup" ''
    set -euo pipefail

    exec ${escapeShellArgs [(getExe pkgs.python3) "${backupSource}/backup.py"]} "$@"
  '';

  mkBackupScript = name: command: configFile:
    pkgs.writeShellScript name ''
      set -euo pipefail

      exec ${escapeShellArgs [(getExe backupScript) command configFile]}
    '';

  initReposScript =
    mkBackupScript "i4-backup-init-repos"
    (
      if cfg.independentCopies
      then "init-staging"
      else "init-repos"
    )
    initReposConfigFile;
  rotateKeysScript = mkBackupScript "i4-backup-rotate-keys" "rotate-keys" rotateKeysConfigFile;
  runBackupScript = mkBackupScript "i4-backup-run-backup" "run-backup" runBackupConfigFile;

  runConfiguredBackupScript = pkgs.writeShellScriptBin "i4-backup-run" ''
    set -euo pipefail

    ${
      if myLib.unifiedModules.checkers.isNixos
      then ''
        exec ${pkgs.systemd}/bin/systemctl start i4-backup.service
      ''
      else if myLib.unifiedModules.checkers.isDarwin
      then let
        launchdUser =
          if config.system.primaryUser != null
          then config.system.primaryUser
          else cfg.backupUser;
      in ''
        launchd_user=${escapeShellArg launchdUser}
        launchd_label=${escapeShellArg config.launchd.user.agents.i4-backup.serviceConfig.Label}
        launchd_uid="$(/usr/bin/id -u "$launchd_user")"

        exec /bin/launchctl kickstart "gui/$launchd_uid/$launchd_label"
      ''
      else ''
        echo "i4-backup-run is only supported on NixOS and nix-darwin" >&2
        exit 1
      ''
    }
  '';
in {
  imports = [
    ./restic-wrappers.nix
    ./metrics.nix
    ./backup-nixos.nix
    ./backup-darwin.nix
  ];

  options.i4.backup = {
    enable = mkEnableOption "restic backups or snapshot relays with remote copies";

    independentCopies = mkEnableOption "parallel destination preparation and copying with verified staging retention";

    statusMetrics = mkOption {
      default = null;
      description = "Optional persistent textfile metrics for snapshot creation results, including unresolved partial backups.";
      type = types.nullOr (types.submodule {
        options = {
          file = mkOption {
            type = types.singleLineStr;
            description = "Absolute .prom file path in a writable node exporter textfile directory.";
          };
          source = mkOption {
            type = types.singleLineStr;
            description = "Stable backup source label, independent of the machine hostname.";
          };
        };
      });
    };

    backupUser = mkOption {
      type = types.singleLineStr;
      default = "root";
      description = "User that runs the backup service.";
    };

    backupGroup = mkOption {
      type = types.singleLineStr;
      default = "root";
      description = "Group that runs the backup service.";
    };

    backupHour = mkOption {
      type = types.ints.between 0 23;
      default = 4;
      description = "Hour of day in local time when the periodic backup runs.";
    };

    backupMinute = mkOption {
      type = types.ints.between 0 59;
      default = 0;
      description = "Minute of the hour in local time when the periodic backup runs.";
    };

    createSnapshots = mkOption {
      type = types.bool;
      default = true;
      description = "Whether to create local snapshots before copying the repository to remotes. Disable this for a repository that receives snapshots from another host.";
    };

    paths = mkOption {
      type = types.listOf types.str;
      default = [];
      description = "Paths that are backed up into the local repository when createSnapshots is enabled.";
    };

    excludes = mkOption {
      type = types.listOf types.str;
      default = [];
      description = "Restic exclude patterns passed to `restic backup --exclude`.";
    };

    keepWithin = mkOption {
      type = types.nullOr types.singleLineStr;
      default = null;
      description = "Retention window passed to `restic forget --keep-within` for the local repository.";
    };

    localRepo = mkOption {
      type = repoType;
      description = "Local restic repository used to create or receive snapshots before they are copied to remotes.";
    };

    remoteRepos = mkOption {
      type = types.attrsOf repoType;
      default = {};
      description = "Remote restic repositories that receive copies from the local repository.";
    };

    internal = {
      initReposScript = mkOption {
        type = types.path;
        readOnly = true;
        description = "Generated script that initializes the configured restic repositories.";
      };

      rotateKeysScript = mkOption {
        type = types.path;
        readOnly = true;
        description = "Generated script that rotates restic repository keys.";
      };

      runBackupScript = mkOption {
        type = types.path;
        readOnly = true;
        description = "Generated script that runs the configured snapshot creation, remote copy, and retention steps.";
      };

      runConfiguredBackupScript = mkOption {
        type = types.package;
        readOnly = true;
        description = "Generated i4-backup-run command that starts the configured backup scheduler job.";
      };

      backupProgram = mkOption {
        type = types.singleLineStr;
        readOnly = true;
        description = "Generated i4-backup executable.";
      };

      initReposConfigFile = mkOption {
        type = types.singleLineStr;
        readOnly = true;
        description = "Generated init-repos JSON config file.";
      };

      rotateKeysConfigFile = mkOption {
        type = types.singleLineStr;
        readOnly = true;
        description = "Generated rotate-keys JSON config file.";
      };

      runBackupConfigFile = mkOption {
        type = types.singleLineStr;
        readOnly = true;
        description = "Generated run-backup JSON config file.";
      };
    };
  };

  config = mkMerge [
    (mkIf cfg.enable {
      i4.backup.internal = {
        inherit
          initReposScript
          rotateKeysScript
          runBackupScript
          ;

        inherit runConfiguredBackupScript;

        backupProgram = getExe backupScript;
        initReposConfigFile = toString initReposConfigFile;
        rotateKeysConfigFile = toString rotateKeysConfigFile;
        runBackupConfigFile = toString runBackupConfigFile;
      };

      environment.systemPackages = [runConfiguredBackupScript];

      assertions = [
        {
          assertion = !cfg.createSnapshots || cfg.paths != [];
          message = "i4.backup.paths must contain at least one path when i4.backup.createSnapshots is enabled";
        }
        {
          assertion = cfg.createSnapshots || cfg.paths == [];
          message = "i4.backup.paths must be empty when i4.backup.createSnapshots is disabled";
        }
      ];
    })
  ];
}
