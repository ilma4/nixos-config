{
  constants,
  pkgs,
  lib,
  ...
}: {
  imports = [
    ../../home/base.nix

    ./sway/session.nix
    ./sway/desktop.nix
    ./sway/idle.nix
    ./sway/input.nix
    ./sway/outputs.nix
    ./sway/waybar.nix
    ./sway/captive-portal.nix

    ./waydroid.nix
    ./theme.nix
    ./ssh-tpm.nix
    ./homelab-trust.nix
    ./top-commands.nix
  ];

  i4.personal.enable = true;
  i4.tmux.autoAttachBash = true;
  i4.zed.enable = true;
  i4.neovim.ide.enable = true;
  i4.dev.enable = true;
  i4.pi.splashBaseUrl = "http://${constants.quicksilver.tailscale-host}:8080/v1";
  i4.herdr.enable = true;
  i4.antigravity-cli.enable = true;
  i4.dev.nix.enable = true;
  i4.dev.jjSigningKey = constants.msi-modern-github-p384-pub-key;

  services.udiskie.enable = true;

  programs.iamb = {
    enable = true;
    settings = {
      default_profile = "nas";
      profiles.nas = {
        user_id = "@ilma4:${constants.nas.matrix-host}";
        url = "https://${constants.nas.tailscale-host}:${toString constants.nas.matrix-tailscale-port}";
      };
    };
  };

  programs.ssh.settings.keenetic = {
    HostName = "192.168.1.1";
    User = "admin";
    Port = 2222;
  };

  programs.ssh.settings.kindle = {
    HostName = "192.168.1.78";
    User = "root";
    Port = 2222;
  };

  programs.ssh.settings.quicksilver = {
    HostName = "quicksilver";
    User = "malakhov";
  };

  programs.zsh.initContent = lib.mkOrder 350 ''
    # Replace the tty1 login shell before prompt setup starts the Git/JJ worker.
    if [[ -o login && $TTY == /dev/tty1 && -z ''${SSH_CONNECTION:-} &&
          -z ''${WAYLAND_DISPLAY:-} && -z ''${DISPLAY:-} ]]; then
      export WLR_RENDERER=vulkan
      exec sway
    fi
  '';

  top-commands.commands = lib.mkOptionDefault {
    suspend = "systemctl suspend";
    sleep = "systemctl suspend";
    reboot = "systemctl reboot";
  };

  # The home.packages option allows you to install Nix packages into your
  # environment.
  home.packages = with pkgs; [
    brave
    libreoffice

    (writers.writePython3Bin "set-power" {
      doCheck = false; # disable PEP style checks
    } (builtins.readFile ../../scripts/set-power.py))
  ];
}
