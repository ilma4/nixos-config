{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) bluetoothManager grim slurp tofi tofi-flags wl-copy;
  headphoneCommand = action:
    pkgs.writeShellScriptBin "wh-1000xm5-${action}" ''
      set -euo pipefail
      # The WH-1000XM5 already paired with this laptop.
      if output="$(${lib.getExe' pkgs.bluez "bluetoothctl"} --timeout 20 ${action} AC:80:0A:93:B1:08 2>&1)"; then
        printf '%s\n' "$output"
      else
        printf '%s\n' "$output" >&2
        ${lib.getExe' pkgs.libnotify "notify-send"} -- "Could not ${action} WH-1000XM5" "$output" || true
        exit 1
      fi
    '';
  connectHeadphones = headphoneCommand "connect";
  disconnectHeadphones = headphoneCommand "disconnect";
  reloadWaybar = pkgs.writeShellScriptBin "reload-waybar" ''
    set -euo pipefail
    exec ${lib.getExe' pkgs.procps "pkill"} --signal USR2 --euid "$EUID" --exact '(waybar|\.waybar-wrapped)'
  '';
  reloadWaybarCommand = lib.getExe reloadWaybar;
  screenshot = pkgs.writeShellScriptBin "screenshot" ''
    set -euo pipefail
    region="$(${slurp})" || exit 0
    [[ -n "$region" ]] || exit 0
    ${grim} -g "$region" - | ${wl-copy} --type image/png
  '';
  screenshotCommand = "${screenshot}/bin/screenshot";
  rebootToWindows = pkgs.writeShellScriptBin "i4-reboot-to-windows" ''
    set -euo pipefail
    # systemd-boot's auto-detected Windows entry, for the next boot only.
    exec ${lib.getExe' pkgs.systemd "systemctl"} --boot-loader-entry=auto-windows reboot
  '';
  confirmRebootToWindows = pkgs.writeShellScript "confirm-reboot-to-windows" ''
    set -euo pipefail
    choice="$(printf '%s\n' 'Cancel' 'Reboot to Windows' |
      ${tofi} ${tofi-flags} --prompt-text='Restart now? ')" || exit 0
    [[ "$choice" == 'Reboot to Windows' ]] || exit 0

    if ! error="$(${lib.getExe rebootToWindows} 2>&1)"; then
      ${lib.getExe' pkgs.libnotify "notify-send"} --urgency=critical 'Could not reboot to Windows' "$error"
      exit 1
    fi
  '';
  toggle-monitor = pkgs.writeShellScriptBin "toggle-monitor" ''
    set -euo pipefail
    ddcutil=${lib.getExe pkgs.ddcutil}
    monitor=(--sn 7WH9B34)
    current="$("$ddcutil" "''${monitor[@]}" --terse getvcp 60)"

    # The U2725QE reports USB-C as 0x19 and DisplayPort as 0x0f.
    case "$current" in
      'VCP 60 SNC x0f') next=0x19 ;;
      'VCP 60 SNC x19'|'VCP 60 SNC x11') next=0x0f ;;
      *) printf 'Unexpected monitor input: %s\n' "$current" >&2; exit 1 ;;
    esac

    if [[ "''${1:-}" == --dry-run ]]; then
      printf '%s -> %s\n' "$current" "$next"
      exit 0
    fi

    # Switching inputs can disconnect the DDC/CI path before readback.
    exec "$ddcutil" "''${monitor[@]}" --noverify setvcp 60 "$next"
  '';
  toggleMonitorCommand = "${toggle-monitor}/bin/toggle-monitor";

  # Workaround: Pavucontrol prefers full-color device icons when both variants
  # exist. Prefer Adwaita's symbolic monitor and headphones icons when available.
  pavucontrol = pkgs.pavucontrol.overrideAttrs (old: {
    postPatch =
      (old.postPatch or "")
      + ''
        substituteInPlace src/mainwindow.cc \
          --replace-fail 'std::string iconName(name ? name : fallback);' 'std::string iconName(name ? name : fallback);
            if (iconName == "video-display" || iconName == "audio-headphones") {
                const auto symbolic = iconName + "-symbolic";
                if (theme->has_icon(symbolic.c_str()))
                    iconName = symbolic;
            }' \
          --replace-fail 'bool MainWindow::on_key_press_event(guint keyval, guint keycode, Gdk::ModifierType state) {' 'bool MainWindow::on_key_press_event(guint keyval, guint keycode, Gdk::ModifierType state) {
            if (keyval == GDK_KEY_Escape && (state & Gtk::Accelerator::get_default_mod_mask()) == Gdk::ModifierType{}) {
                close();
                return true;
            }'
      '';
  });
in {
  home.packages = [
    pkgs.wl-clipboard
    pkgs.grim
    pkgs.swayosd
    pavucontrol
    pkgs.adwaita-icon-theme # Provides Pavucontrol's audio-device icons.
    pkgs.networkmanagerapplet # Exposes nm-applet's tray icons to Waybar.
    pkgs.nerd-fonts.jetbrains-mono
    pkgs.font-awesome_5
    screenshot
    reloadWaybar
    rebootToWindows
    pkgs.pending-kernel
    connectHeadphones
    disconnectHeadphones
    (pkgs.makeDesktopItem {
      name = "i4-reboot-to-windows";
      desktopName = "Reboot to Windows";
      comment = "Restart into Windows for the next boot only";
      exec = "${confirmRebootToWindows}";
      icon = "system-reboot";
    })
    (pkgs.makeDesktopItem {
      name = "reload-waybar";
      desktopName = "Reload Waybar";
      exec = reloadWaybarCommand;
      icon = "view-refresh";
    })
    (pkgs.makeDesktopItem {
      name = "screenshot";
      desktopName = "Screenshot";
      exec = screenshotCommand;
      icon = "applets-screenshooter";
    })
    toggle-monitor
    (pkgs.makeDesktopItem {
      name = "toggle-monitor";
      desktopName = "Toggle Monitor";
      comment = "Switch the Dell monitor between USB-C and DisplayPort";
      exec = toggleMonitorCommand;
      icon = "video-display";
    })
  ];

  xdg.configFile."bluetui/config.toml".text = ''
    esc_quit = true
  '';

  xdg.configFile."mpv/mpv.conf".text = ''
    hwdec=vaapi
  '';

  # Pavucontrol still asks for emblem-default; use Adwaita's monochrome checkmark.
  xdg.dataFile."icons/hicolor/scalable/actions/emblem-default-symbolic.svg".source = "${pkgs.adwaita-icon-theme}/share/icons/Adwaita/symbolic/actions/object-select-symbolic.svg";

  top-commands = {
    tofi-command = "${tofi} ${tofi-flags}";
    commands = lib.mkOptionDefault {
      Screenshot = screenshotCommand;
      "Reload Waybar" = reloadWaybarCommand;
      "Reboot to Windows" = "${confirmRebootToWindows}";
      Bluetooth = bluetoothManager;
      "Connect WH-1000XM5" = lib.getExe connectHeadphones;
      "Disconnect WH-1000XM5" = lib.getExe disconnectHeadphones;
      toggle-monitor = toggleMonitorCommand;
    };
  };

  programs.tofi.enable = true;

  # Tofi uses directory mtimes to invalidate its app list. Nix profile switches
  # can change the desktop entries without changing those mtimes, so clear
  # the app-list cache at activation and leave launch history intact.
  home.activation.invalidateTofiDrunCache = lib.hm.dag.entryAfter ["writeBoundary"] ''
    run rm -f -- ${lib.escapeShellArg "${config.xdg.cacheHome}/tofi-drun"}
  '';
}
