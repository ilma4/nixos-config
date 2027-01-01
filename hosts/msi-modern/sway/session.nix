{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) foot tofi tofi-flags;
  waybar = "${pkgs.waybar}/bin/waybar";
  nm-applet = "${pkgs.networkmanagerapplet}/bin/nm-applet --indicator";
  sway-audio-idle-inhibit = "${pkgs.sway-audio-idle-inhibit}/bin/sway-audio-idle-inhibit";
in {
  fonts.fontconfig.enable = true;
  programs.foot = {
    enable = true;
    settings.main.font = "JetBrainsMono Nerd Font Mono:size=11";
  };

  wayland.windowManager.sway.systemd.xdgAutostart = true;

  services.kdeconnect = {
    enable = true;
    indicator = true;
  };

  services.mako = {
    enable = true;
    settings.default-timeout = 5000;
  };

  services.swayosd.enable = true;

  services.playerctld.enable = true;
  # Bridge Bluetooth headphone playback controls to MPRIS players via BlueZ.
  services.mpris-proxy.enable = true;

  wayland.windowManager.sway.enable = true;

  systemd.user.services.sway-audio-idle-inhibit = {
    Unit = {
      Description = "Inhibit Sway idle actions during audio playback";
      PartOf = ["sway-session.target"];
    };
    Service = {
      ExecStart = sway-audio-idle-inhibit;
      Restart = "on-failure";
      RestartSec = 5;
    };
    Install.WantedBy = ["sway-session.target"];
  };

  wayland.windowManager.sway.config = {
    modifier = "Mod4";
    focus.wrapping = "yes";
    bars = [{command = waybar;}];
    window.titlebar = false;
    terminal = foot;
    startup = [
      {command = nm-applet;}
    ];

    # TODO: get rid of `env` hack
    menu = "env PATH=\"/home/ilma4/.nix-profile/bin:$PATH\" ${tofi}-drun --drun-launch=true ${tofi-flags}";
  };

  wayland.windowManager.sway.config.window.commands = [
    {
      command = "inhibit_idle fullscreen";
      criteria = {
        class = "^.*";
        app_id = "^.*";
      };
    }
    {
      command = "opacity 0.8, floating enable, sticky enable, resize set 40 ppt 70 ppt, border pixel 10";
      criteria.app_id = "floating-term";
    }
    {
      command = "floating enable, resize set 60 ppt 60 ppt, move position center";
      criteria.app_id = "^bluetui$";
    }
    {
      command = "floating enable";
      criteria = {
        # Match Brave's extension-window format without pinning the ID or profile.
        app_id = "^brave-[a-p]{32}-.+$";
        title = "^Bitwarden$";
      };
    }
  ];
}
