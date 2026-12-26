{
  config,
  constants,
  inputs,
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: {
  imports = let
    modules = ../../modules;
  in [
    inputs.home-manager.nixosModules.home-manager
    inputs.sops-nix.nixosModules.sops
    inputs.disko.nixosModules.disko

    "${modules}/sops.nix"
    "${modules}/android-emulator.nix"
    "${modules}/apps.nix"
    "${modules}/desktop-fonts.nix"
    "${modules}/ssh-tpm-host-key.nix"

    # Include the results of the hardware scan.
    ./hardware-configuration.nix
    ./backup.nix
    ./oo7.nix
    ./llama.nix
    ./adb.nix
    ./remote-builder.nix
    ./headphone-eq.nix
    ./spellcheck.nix
    ./brave.nix
    ./firefox.nix
  ];

  # The in-tree msi_ec driver rejects this laptop's 14D3EMS1.116 firmware.
  # The packaged driver supports it and exposes battery charge thresholds.
  boot.extraModulePackages = [config.boot.kernelPackages.msi-ec];
  boot.kernelModules = ["msi-ec"];

  services.fwupd.daemonSettings = {
    # Keep idle shutdown enabled even when startup exceeds fwupd's 500 ms threshold.
    IdleInhibitStartupThreshold = 0;
    IdleTimeout = 30;
  };

  systemd.timers.fwupd-refresh.timerConfig = {
    # Clear the upstream hourly schedule before setting the daily one.
    OnCalendar = ["" "*-*-* 03:00:00"];
    RandomizedDelaySec = "0";
    AccuracySec = "1s";
  };

  systemd.services.battery-charge-limit = {
    description = "Limit battery charging to 80%";
    wantedBy = ["multi-user.target"];
    requires = ["systemd-modules-load.service"];
    after = ["systemd-modules-load.service"];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    # MSI firmware fixes the start threshold at 10% below the end threshold.
    script = ''
      set -euo pipefail
      echo 80 > /sys/class/power_supply/BAT1/charge_control_end_threshold
    '';
  };

  disko.devices.disk.main = {
    type = "disk";
    device = "/dev/disk/by-path/pci-0000:01:00.0-nvme-1";
    content = {
      type = "gpt";
      partitions = {
        ESP = {
          size = "1G";
          type = "EF00";
          content = {
            type = "filesystem";
            format = "vfat";
            mountpoint = "/boot";
            mountOptions = ["umask=0077"];
          };
        };
        luks = {
          # Leave the final 100 GiB of the SSD unpartitioned.
          end = "-100G";
          content = {
            type = "luks";
            name = "crypted";
            settings.allowDiscards = true;
            content = {
              type = "btrfs";
              extraArgs = ["-f"];
              subvolumes = {
                "@root" = {
                  mountpoint = "/";
                  mountOptions = ["compress=zstd"];
                };
                "@home" = {
                  mountpoint = "/home";
                  mountOptions = ["compress=zstd"];
                };
                "@nix" = {
                  mountpoint = "/nix";
                  mountOptions = [
                    "compress=zstd"
                    "noatime"
                  ];
                };
              };
            };
          };
        };
      };
    };
  };

  i4.swap = {
    zswapEnable = true;
    swapEnable = true;
    swapSize = 48 * 1024; # 48 GiB
  };
  boot.zswap.maxPoolPercent = 50;

  i4.avahi.enable = true;
  i4.initrd-ssh.enable = true;
  i4.deploy.enable = true;

  # Trust the NAS reverse proxy's self-signed homelab certificate.
  security.pki.certificateFiles = [../../certs/wildcard-ec.crt];

  # Reach the NAS HTTPS proxy and Pi-hole through advertised host routes.
  services.tailscale = {
    useRoutingFeatures = "client";
    extraSetFlags = ["--accept-routes=true"];
  };

  # Linux looks up Tailscale's routing table before the main table, even when
  # the LAN has a more specific route. Prefer a connected LAN route, while
  # falling back to Tailscale when away from home (ignore the default route).
  networking.localCommands = ''
    set -euo pipefail
    ip -4 rule del priority 5000 to 192.168.1.0/24 lookup main suppress_prefixlength 0 2>/dev/null || true
    ip -4 rule add priority 5000 to 192.168.1.0/24 lookup main suppress_prefixlength 0
  '';

  # Prometheus node exporter: monitoring over Tailscale
  services.prometheus.exporters.node = {
    enable = true;
    openFirewall = true;
    firewallFilter = "-i tailscale0 -p tcp -m tcp --dport 9100";
  };

  services.prometheus.exporters.smartctl = {
    listenAddress = "0.0.0.0";
    openFirewall = true;
    firewallFilter = "-i tailscale0 -p tcp -m tcp --dport 9633";
  };

  # Use the systemd-boot EFI boot loader.
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;

  networking.hostName = "msi-modern"; # Define your hostname.

  # Initialize the USB-C DisplayPort output for the LUKS prompt.
  boot.initrd.kernelModules = ["i915"];

  boot.initrd.availableKernelModules = [
    "xhci_pci"

    # Replace with the driver reported by ethtool.
    "r8152"
  ];

  # DHCP for ethernet to usb adapters
  boot.initrd.systemd.network.networks."10-lan" = {
    matchConfig.Name = "en*";
    # "ipv4" to start dhcp client only on ipv4 and speed up the boot
    # "yes" will start two dhcp clients (both on ipv4 and ipv6) which works
    # but may be slower
    networkConfig.DHCP = "ipv4";
  };

  # Configure network connections interactively with nmcli or nmtui.
  networking.networkmanager.enable = true;
  networking.networkmanager.settings.connectivity = {
    enabled = true;
    # Plain HTTP allows captive portals to intercept the probe.
    uri = "http://nmcheck.gnome.org/check_network_status.txt";
    response = "NetworkManager is online";
  };
  networking.networkmanager.dispatcherScripts = let
    nmcli = lib.getExe' config.networking.networkmanager.package "nmcli";
  in [
    {
      source = pkgs.writeShellScript "prefer-wired-over-keenetic" ''
        set -euo pipefail
        export LC_ALL=C
        wired=4597d55c-1a4a-35d7-8b0b-c8a6d867fdd5 # Wired connection 1
        wifi=f65a6921-df5f-4503-bc7e-b50cd06e8f0b # Keenetic-2593-5G
        user=ilma4
        event="''${CONNECTION_UUID:-}:$2"

        # The Wi-Fi PSK is agent-owned (oo7 keyring), so nmcli must run as
        # the user with their session bus to fetch it. The dispatcher runs
        # as root, where NetworkManager reports "No agents were available".
        # Fall back to a plain nmcli call when no user session exists.
        nmcli_as_user() {
          local uid
          uid=$(id -u "$user" 2>/dev/null || true)
          if [[ -n $uid && -S "/run/user/$uid/bus" ]]; then
            ${pkgs.util-linux}/bin/runuser -u "$user" -- env \
              HOME="/home/$user" \
              XDG_RUNTIME_DIR="/run/user/$uid" \
              DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
              "${nmcli}" "$@"
          else
            "${nmcli}" "$@"
          fi
        }

        # Also catch Wi-Fi coming up after Ethernet, e.g. during boot.
        case "$event" in
          "$wired:up"|"$wired:down"|"$wifi:up") ;;
          *) exit 0 ;;
        esac

        # Dispatcher events can be queued; use the current activation state.
        active=$'\n'"$(nmcli_as_user -t -f UUID,STATE connection show --active)"$'\n'
        if [[ $active == *$'\n'"$wired:activated"$'\n'* ]]; then
          if [[ $active == *$'\n'"$wifi:"* ]]; then
            nmcli_as_user --wait 5 connection down uuid "$wifi"
          fi
        elif [[ $event == "$wired:down" && $active != *$'\n'"$wifi:"* ]]; then
          nmcli_as_user --wait 20 connection up uuid "$wifi"
        fi
      '';
    }
  ];
  users.users.ilma4.extraGroups = ["networkmanager"];

  # Let btop read Intel i915 performance counters without relaxing perf access system-wide.
  security.wrappers.btop = {
    source = lib.getExe pkgs.btop;
    owner = "root";
    group = "wheel";
    permissions = "u=rx,g=rx,o=";
    capabilities = "cap_perfmon+ep";
  };

  # Expose the monitor's DDC/CI bus to the local Sway session.
  hardware.i2c.enable = true;

  hardware.bluetooth = {
    enable = true;
    # Disable LE so this laptop doesn't connect to my headphones while they're connected to another device.
    settings.General.ControllerMode = "bredr";
  };

  # Select internationalisation properties.
  # i18n.defaultLocale = "en_US.UTF-8";
  # console = {
  #   font = "Lat2-Terminus16";
  #   keyMap = "us";
  #   useXkbConfig = true; # use xkb.options in tty.
  # };

  programs.sway.enable = true;
  virtualisation.waydroid = {
    enable = true;
    # Waydroid prefers iptables-legacy, which this host's kernel does not provide.
    # Use nftables for Waydroid without changing the host firewall backend.
    package = pkgs.waydroid-nftables;
  };
  # Keep the container service available without starting it at boot.
  systemd.services.waydroid-container.wantedBy = lib.mkForce [];
  services.udisks2.enable = true;
  services.gvfs.enable = true;
  programs.ausweisapp.enable = true;
  # Allow smartphone card reader discovery from the LAN only.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p udp -s 192.168.1.0/24 --dport 24727 -j nixos-fw-accept
  '';
  programs.steam.enable = true;
  hardware.graphics.extraPackages = with pkgs; [
    intel-media-driver
    vpl-gpu-rt
  ];

  # Qt's GTK3 integration and unwrapped GTK apps need the desktop settings schema.
  environment.sessionVariables.XDG_DATA_DIRS = [
    (constants.gsettings-desktop-schema-data-dir pkgs.gsettings-desktop-schemas)
  ];

  xdg.portal = {
    enable = true;
    wlr.enable = true;
    extraPortals = [pkgs.darkman];
    config.sway."org.freedesktop.impl.portal.Settings" = ["darkman" "gtk"];
  };

  # OBS asks for both monitors and windows. The portal skips Slurp for those
  # requests, and without a menu picker OBS reports the selection as cancelled.
  # Expose Tofi as wmenu only to this service so monitor-only requests still
  # use Slurp's click-to-select picker by default.
  systemd.user.services.xdg-desktop-portal-wlr.path = [
    (pkgs.writeShellScriptBin "wmenu" ''
      set -euo pipefail
      exec ${lib.getExe pkgs.tofi} --prompt-text='Select a source to share: '
    '')
  ];

  # Configure keymap in X11
  # services.xserver.xkb.layout = "us";
  # services.xserver.xkb.options = "eurosign:e,caps:escape";

  # Enable CUPS to print documents.
  # services.printing.enable = true;

  services.pipewire = {
    enable = true;
    pulse.enable = true;
  };

  # Enable touchpad support.
  services.libinput.enable = true;

  i4.apps.enable = true;
  i4.apps.apps.zed-editor.enable = false; # Use Home Manager's wrapped Zed.

  # The migrated mail profile was last opened with Thunderbird 159.
  programs.thunderbird.package =
    if lib.versionAtLeast pkgs.thunderbird.version "159.0"
    then pkgs.thunderbird
    else pkgs-unstable.thunderbird;

  # List packages installed in system profile.
  # You can use https://search.nixos.org/ to find more packages (and options).
  environment.systemPackages = with pkgs; [
    wget
  ];

  home-manager.users = {
    "ilma4" = import ./home.nix;
  };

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
  system.stateVersion = "25.11"; # Did you read the comment?
}
