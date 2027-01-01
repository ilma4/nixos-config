{
  config,
  constants,
  lib,
  pkgs,
  ...
}: let
  # NAS /srv backups run as root. The Hetzner remote is served by rclone over
  # SSH on port 23, restricted to the append-only /home/nas-server endpoint.
  backupKnownHosts = "/var/lib/i4-backup/known_hosts";
  nasServerToHetzerKey = constants.backup-ssh-keys.nas-to-hetzer-storage-nas-server;
  hetzerStorageBoxRcloneProgram = "${lib.getExe pkgs.openssh} -F /dev/null -i ${config.sops.secrets.${nasServerToHetzerKey.private-secret}.path} -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=${backupKnownHosts} -p 23 u478838@u478838.your-storagebox.de rclone";
in {
  imports = [./quicksilver.nix ./monitoring.nix];

  sops.secrets.${constants.nas.restic-server.password-secret} = {
    owner = "root";
    group = "root";
  };
  sops.secrets.${constants.nas-server-hetzner.password-secret} = {
    owner = "root";
    group = "root";
    mode = "0400";
  };
  sops.secrets.${nasServerToHetzerKey.private-secret} = {
    owner = "root";
    group = "root";
    mode = "0400";
  };
  sops.secrets.${nasServerToHetzerKey.public-secret} = {
    owner = "root";
    group = "root";
  };

  i4.backup = {
    enable = true;
    statusMetrics = {
      file = "/var/lib/i4-backup-metrics/backup.prom";
      source = "nas-server";
    };
    metrics = {
      enable = true;
      pushgatewayBaseUrl = "http://127.0.0.1:9091";
    };
    paths = ["/srv"];
    independentCopies = true;
    keepWithin = "7d";
    backupHour = 4;
    backupMinute = 0;
    # Snapshots are first created on the SSD staging repo, then copied to
    # the HDD repo and the append-only Hetzner repo by i4-backup.
    localRepo = {
      location = constants.nas.restic-server.local-location;
      passwordFile = config.sops.secrets.${constants.nas.restic-server.password-secret}.path;
    };
    remoteRepos = {
      hdd = {
        requiredMount = "/mnt/hdd";
        location = constants.nas.restic-server.hdd-location;
        passwordFile = config.sops.secrets.${constants.nas.restic-server.password-secret}.path;
      };
      hetzner = {
        location = "rclone:${constants.nas-server-hetzner.repo}";
        passwordFile = config.sops.secrets.${constants.nas-server-hetzner.password-secret}.path;
        extraResticArgs = [
          "-o"
          "rclone.program=${hetzerStorageBoxRcloneProgram}"
          "-o"
          "rclone.args=serve restic --stdio --append-only"
        ];
      };
    };
  };

  systemd.tmpfiles.rules = [
    "d /var/lib/i4-backup 0700 root root -"
    "f ${backupKnownHosts} 0600 root root -"
  ];

  # Only staging is mandatory. The HDD worker triggers and checks its automount.
  systemd.services.i4-backup-init-local.unitConfig.RequiresMountsFor = ["/mnt/ssd"];
  systemd.services.i4-backup-rotate-keys.unitConfig.RequiresMountsFor = ["/mnt/ssd"];
  systemd.services.i4-backup.unitConfig.RequiresMountsFor = ["/mnt/ssd"];
}
