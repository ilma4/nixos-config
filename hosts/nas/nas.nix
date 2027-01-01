{
  config,
  lib,
  pkgs,
  inputs,
  constants,
  ...
}: let
  configureHddStandbyTimeout = ''
    set -euo pipefail

    for disk in ${lib.escapeShellArgs (builtins.attrValues constants.nas.hdds)}; do
      if [[ -b "$disk" ]]; then
        ${pkgs.hdparm}/bin/hdparm -S 12 "$disk"
      else
        echo "Skipping missing HDD: $disk" >&2
      fi
    done
  '';

  # NAS /srv backups run as root. The Hetzner remote is served by rclone over
  # SSH on port 23, restricted to the append-only /home/nas-server endpoint.
  backupKnownHosts = "/var/lib/i4-backup/known_hosts";
  nasServerToHetzerKey = constants.backup-ssh-keys.nas-to-hetzer-storage-nas-server;
  hetzerStorageBoxRcloneProgram = "${lib.getExe pkgs.openssh} -F /dev/null -i ${config.sops.secrets.${nasServerToHetzerKey.private-secret}.path} -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=${backupKnownHosts} -p 23 u478838@u478838.your-storagebox.de rclone";
in {
  imports = let
    modules = ../../modules;
  in [
    inputs.home-manager.nixosModules.home-manager
    inputs.sops-nix.nixosModules.sops

    ./hardware-configuration.nix
    ./hdd.nix
    ./ssd.nix
    ./quicksilver-backup.nix
    ./backup-monitoring.nix
    ./remote-builder.nix

    "${modules}/sops.nix"
    "${modules}/notifications.nix"
    "${modules}/docker-compose.nix"
    "${modules}/ssh-tpm-host-key.nix"
    ./samba.nix

    ./hdd-idle-guard.nix
    ./pending-kernel.nix
    # ./hoopsnake.nix
    # ./agent-dev-box.nix # issues with nixpkgs not having overlays in container unlike on host

    "${modules}/server.nix"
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

    # ./docker-services/rssalchemy.nix

    ./dashboard.nix
    ./prometheus/prometheus.nix
    ./docker-services/pihole.nix
    # ./lidarr.nix
  ];

  i4.swap.zswapEnable = true;
  i4.swap.swapEnable = true;
  i4.avahi.enable = true;
  i4.sops.enable = true;
  i4.notifications.enable = true;
  i4.dockerComposeEnable = true;
  i4.initrd-ssh.enable = true;
  i4.deploy.enable = true;

  # Advertise the NAS on its LAN, without reflecting mDNS through VM and
  # container interfaces. Thread discovery uses OTBR's enp2s0 backbone.
  services.avahi.settings = {
    server.allow-interfaces = ["enp2s0"];
    reflector.enable-reflector = lib.mkForce false;
  };

  # Let Avahi manage its PID file under ProtectSystem=strict.
  # Remove once locked nixpkgs includes 4857abc1c946 (nixos/avahi: add /run/avahi-daemon to ReadWritePaths=).
  systemd.services.avahi-daemon.serviceConfig.ReadWritePaths = ["/run/avahi-daemon"];

  # TPM2 is enrolled separately with systemd-cryptenroll, bound to PCR 7.
  # Keep the existing LUKS passphrase slot for console/initrd SSH fallback.
  boot.initrd.systemd.tpm2.enable = true;
  boot.initrd.luks.devices.root.crypttabExtraOpts = ["tpm2-device=auto"];

  services.ntfy-sh = {
    enable = true;
    settings = {
      base-url = constants.ntfy.base-url;
      listen-http = "0.0.0.0:${toString constants.ntfy.port}";
      behind-proxy = true;
      # Forward poll requests through ntfy.sh for instant iOS delivery.
      upstream-base-url = "https://ntfy.sh";
    };
  };

  # Use the systemd-boot EFI boot loader.
  boot.loader = {
    efi = {
      canTouchEfiVariables = true;
    };
    systemd-boot = {
      enable = true;
    };
  };

  hardware.bluetooth.enable = true; # enables support for Bluetooth

  # ASUS USB-BT500 (RTL8761BU, 0b05:190e): the only USB device on the bus
  # allowed to runtime-suspend, and it reset-storms on scan-disable timeouts
  # (command 0x2042 tx timeout). Keep it powered; the Zigbee dongles on the
  # same bus already run with power/control=on and are stable.
  services.udev.extraRules = ''
    SUBSYSTEM=="usb", ATTRS{idVendor}=="0b05", ATTRS{idProduct}=="190e", TEST=="power/control", ATTR{power/control}="on", ATTR{power/autosuspend_delay_ms}="-1"
  '';
  boot.extraModprobeConfig = ''
    options btusb enable_autosuspend=0
  '';

  networking.hostName = "nas"; # Define your hostname.

  # Do not let dhcpcd manage virtual interfaces.
  networking.dhcpcd.allowInterfaces = ["enp2s0"];

  networking.nameservers = ["192.168.1.200" "1.1.1.1" "8.8.8.8"];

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

  # suspend sata hdds after 1 minute of inactivity
  systemd.services.hdd-standby-timeout = {
    description = "Configure SATA HDD standby timeout";
    wantedBy = ["multi-user.target"];
    script = configureHddStandbyTimeout;
    serviceConfig = {
      Type = "oneshot";
      # Reapplying hdparm -S wakes sleeping HDDs; only run once per boot.
      RemainAfterExit = true;
    };
  };

  systemd.services.hdd-standby-timeout-resume = {
    description = "Configure SATA HDD standby timeout after resume";
    wantedBy = ["sleep.target"];
    before = ["sleep.target"];
    unitConfig.StopWhenUnneeded = true;
    script = ''
      set -euo pipefail
      :
    '';
    preStop = configureHddStandbyTimeout;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
  };

  services.prometheus.node-exporter-docker.enable = true;
  services.printing.enable = false;

  # accept all incoming connections from tailscale
  networking.firewall.trustedInterfaces = ["tailscale0"];
  networking.firewall.allowedTCPPorts = [constants.ntfy.port];

  services.btrfs.autoScrub.enable = true;

  home-manager.users = {
    "ilma4" = import ./home.nix;
  };

  environment.pathsToLink = ["/share/zsh"];

  environment.systemPackages = with pkgs; [
    config.boot.kernelPackages.x86_energy_perf_policy
    hdparm
    smartmontools
  ];

  services.smartd.extraOptions = ["--interval=86400"]; # run checks every 24 hours # TODO reset to default when switch to SSD

  security.sudo.extraRules = [
    {
      users = [config.users.users.ilma4.name];
      commands = [
        {
          command = "ALL";
          options = ["NOPASSWD"];
        }
      ];
    }
  ];

  # programs.nix-ld.enable = true;

  # This option defines the first version of NixOS you have installed on this particular machine,
  # and is used to maintain compatibility with application data (e.g. databases) created on older NixOS versions.
  #
  # Most users should NEVER change this value after the initial install, for any reason,
  # even if you've upgraded your system to a new NixOS release.
  #
  # This value does NOT affect the Nixpkgs version your packages and OS are pulled from,
  # so changing it will NOT upgrade your system - see https://nixos.org/manual/nixos/stable/#sec-upgrading for how
  # to actually do that.
  #
  # This value being lower than the current NixOS release does NOT mean your system is
  # out of date, out of support, or vulnerable.
  #
  # Do NOT change this value unless you have manually inspected all the changes it would make to your configuration,
  # and migrated your data accordingly.
  #
  # For more information, see `man configuration.nix` or https://nixos.org/manual/nixos/stable/options#opt-system.stateVersion .
  system.stateVersion = "24.05"; # Did you read the comment?
}
