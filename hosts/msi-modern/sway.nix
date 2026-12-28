{
  config,
  lib,
  pkgs,
  ...
}: let
  swaylock = "${pkgs.swaylock}/bin/swaylock";
  swaymsg = "${pkgs.sway}/bin/swaymsg";
  setXwaylandDpi = pkgs.writeShellScript "sway-set-xwayland-dpi" ''
    set -euo pipefail
    [[ -n "''${DISPLAY:-}" ]] || exit 0
    ${lib.getExe pkgs.gawk} -v scale="$SWAY_XWAYLAND_SCALE" 'BEGIN { printf "Xft.dpi: %.0f\n", 96 * scale }' |
      ${lib.getExe pkgs.xrdb} -quiet -merge
  '';
  lockScreen = pkgs.writeShellScript "lock-screen" ''
    set -euo pipefail

    # Never power off the displays until Sway confirms the session is locked.
    coproc locker { exec ${swaylock} -c 000000 --ready-fd 3 3>&1 1>&2; }
    lockerPid=$!
    readyFd="''${locker[0]:-}"
    if [[ -n "$readyFd" ]] && read -r -u "$readyFd"; then
      # Use a one-shot idle timer so the input that launched Tofi's command
      # doesn't immediately wake the displays again.
      ${lib.getExe config.services.swayidle.package} -C /dev/null -w \
        timeout 1 '${swaymsg} "output * power off"' \
        resume '${swaymsg} "output * power on"; kill -TERM "$PPID"' &
      idlePid=$!
      cleanup() {
        kill "$idlePid" 2>/dev/null || true
        wait "$idlePid" || true
        ${swaymsg} "output * power on" || true
      }
      trap cleanup EXIT
      trap 'exit 1' HUP INT TERM
    fi
    wait "$lockerPid"
  '';
  dell = "Dell Inc. DELL U2725QE 7WH9B34";
  # From Dell's U2725QE driver: https://www.catalog.update.microsoft.com/Search.aspx?q=U2725QE
  dellDisplayP3Profile =
    pkgs.runCommand "Dell_U2725QE_DisplayP3_v2.icm" {nativeBuildInputs = [pkgs.xz];} ''
      set -euo pipefail
      xz -dc ${./Dell_U2725QE_DisplayP3_v2.icm.xz} > "$out"
    '';
  keychronKeymap = pkgs.writeText "keychron.xkb" ''
    xkb_keymap {
      xkb_keycodes { include "evdev+aliases(qwerty)" };
      xkb_types { include "complete" };
      xkb_compat { include "complete" };
      xkb_symbols {
        include "pc+us+ru:2+inet(evdev)+group(alt_space_toggle):1+group(alt_space_toggle):2+altwin(swap_alt_win)+capslock(escape)+compose(rwin)"
        // The swap adds Right Win to Mod1; Compose should not act as Alt.
        modifier_map None { <RWIN> };
      };
    };
  '';
  waybar = "${pkgs.waybar}/bin/waybar";
  nm-applet = "${pkgs.networkmanagerapplet}/bin/nm-applet --indicator";
  modifier = config.wayland.windowManager.sway.config.modifier;
  grim = "${pkgs.grim}/bin/grim";
  wl-copy = "${pkgs.wl-clipboard}/bin/wl-copy";
  wl-paste = "${pkgs.wl-clipboard}/bin/wl-paste";
  playerctl = lib.getExe' config.services.playerctld.package "playerctl";
  slurp = "${pkgs.slurp}/bin/slurp";
  swayosd = "${pkgs.swayosd}/bin/swayosd-client";
  termWithName = "${foot} --app-id";
  tofi = "${pkgs.tofi}/bin/tofi";
  tofi-flags = "--width 800 --height 700  --font ${pkgs.jetbrains-mono}/share/fonts/TTF/JetBrainsMono-Light.ttf";
  foot = lib.getExe config.programs.foot.package;
  bluetoothManager = "${termWithName} bluetui --title=Bluetooth ${lib.getExe pkgs.bluetui}";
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
  sway-audio-idle-inhibit = "${pkgs.sway-audio-idle-inhibit}/bin/sway-audio-idle-inhibit";
  systemctl = "${lib.getExe' pkgs.systemd "systemctl"} --user";
  sleepInhibitor = mode: "waybar-keep-awake@${mode}.service";
  displayInhibitor = sleepInhibitor "display";
  systemInhibitor = sleepInhibitor "system";
  displayInhibited = "${systemctl} is-active --quiet ${displayInhibitor}";
  sleepInhibited = "${displayInhibited} ${systemInhibitor}";
  # Waybar draws square SVGs instead of font glyphs with asymmetric bearings.
  sleepIcon = name: paths:
    pkgs.writeText "waybar-${name}.svg" ''
      <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24"
           fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        ${paths}
      </svg>
    '';
  cupPath = ''
    <path d="M4 8h13v6a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4zM17 9h2a2.5 2.5 0 0 1 0 5h-2M3 21h16M8 3v2m5-2v2"/>
  '';
  sleepControl = let
    signal = 9;
    displayIcon = sleepIcon "display-awake" ''
      <rect x="3" y="7" width="18" height="12" rx="2"/>
      <path d="M9 22h6m-3-3v3M7 3l1 1m4-2v2m5-1-1 1"/>
    '';
    systemIcon = sleepIcon "sleep-blocked" cupPath;
    normalIcon = sleepIcon "sleep-allowed" ''
      ${cupPath}
      <path d="m4 4 16 16" stroke="#2d3436" stroke-width="5"/>
      <path d="m4 4 16 16"/>
    '';
    command = pkgs.writeShellScript "waybar-sleep-mode" ''
      set -euo pipefail
      case "$1" in
        status)
          if ${displayInhibited}; then
            printf '%s\n' '${displayIcon}' 'Display stays on · click to allow display sleep'
          elif ${systemctl} is-active --quiet ${systemInhibitor}; then
            printf '%s\n' '${systemIcon}' 'System sleep blocked · click to allow sleep'
          else
            printf '%s\n' '${normalIcon}' 'Sleep allowed · click to keep the display on'
          fi
          ;;
        cycle)
          # Serialize clicks from Waybar instances on different outputs.
          exec 9>"$XDG_RUNTIME_DIR/waybar-sleep-mode.lock"
          ${lib.getExe' pkgs.util-linux "flock"} 9
          if ${displayInhibited}; then
            ${systemctl} start ${systemInhibitor}
            ${systemctl} stop ${displayInhibitor}
          elif ${systemctl} is-active --quiet ${systemInhibitor}; then
            ${systemctl} stop ${systemInhibitor}
          else
            ${systemctl} start ${displayInhibitor}
          fi
          ${lib.getExe' pkgs.procps "pkill"} --signal RTMIN+${toString signal} --require-handler --euid "$EUID" --exact '(waybar|\.waybar-wrapped)' || true
          ;;
      esac
    '';
  in {
    inherit signal;
    exec = "${command} status";
    on-click = "${command} cycle";
    interval = 10;
    size = 18;
  };
  holdSleepInhibitor = pkgs.writeShellScript "hold-waybar-sleep-inhibitor" ''
    set -euo pipefail
    # Report the service ready only after systemd-inhibit has acquired its lock.
    export NOTIFY_SOCKET="$WAYBAR_NOTIFY_SOCKET"
    ${lib.getExe' pkgs.systemd "systemd-notify"} --ready
    exec ${lib.getExe' pkgs.coreutils "sleep"} infinity
  '';
  startSleepInhibitor = pkgs.writeShellScript "start-waybar-sleep-inhibitor" ''
    set -euo pipefail
    # systemd-inhibit clears NOTIFY_SOCKET from its child's environment.
    export WAYBAR_NOTIFY_SOCKET="$NOTIFY_SOCKET"
    exec ${lib.getExe' pkgs.systemd "systemd-inhibit"} --what=sleep --mode=block --who=Waybar --why="Keep the system awake" ${holdSleepInhibitor}
  '';
  nightLightUnit = "wlsunset.service";
  nightLightControl = pkgs.writeShellScript "waybar-night-light" ''
    set -euo pipefail
    case "$1" in
      status)
        if ${systemctl} is-active --quiet ${nightLightUnit}; then
          printf '%s\n' '{"text":"󰖔","tooltip":"Night light: scheduled · click to disable"}'
        else
          printf '%s\n' '{"text":"󰖨","tooltip":"Night light: off · click to enable schedule"}'
        fi
        ;;
      toggle)
        if ${systemctl} is-active --quiet ${nightLightUnit}; then
          exec ${systemctl} stop ${nightLightUnit}
        else
          exec ${systemctl} start ${nightLightUnit}
        fi
        ;;
    esac
  '';
  waybarNightLight = {
    exec = "${nightLightControl} status";
    on-click = "${nightLightControl} toggle";
    interval = 30;
    exec-on-event = true;
    return-type = "json";
  };

  hdrControl = let
    jq = lib.getExe pkgs.jq;
  in pkgs.writeShellScript "waybar-hdr" ''
    set -euo pipefail
    # Match the monitor by EDID, but toggle only its active connector.
    output="$(${swaymsg} -rt get_outputs | ${jq} -c --arg dell ${lib.escapeShellArg dell} '
      first(.[] | select(.active and ([.make, .model, .serial] | join(" ")) == $dell)) // empty
    ')"
    if [[ -z "$output" ]]; then
      [[ "$1" != status ]] || printf '%s\n' '{"text":""}'
      exit 0
    fi

    case "$1" in
      status)
        ${jq} -c '
          if .hdr then {text: "HDR on", tooltip: "Dell HDR is on · click to turn off"}
          elif .features.hdr then {text: "HDR off", tooltip: "Dell HDR is off · click to turn on"}
          else {text: "HDR n/a", tooltip: "HDR is not supported by the current output and renderer"}
          end
        ' <<< "$output"
        ;;
      toggle)
        if ${jq} -e '.features.hdr' <<< "$output" >/dev/null; then
          connector="$(${jq} -r '.name' <<< "$output")"
          exec ${swaymsg} -q "output \"$connector\" hdr toggle"
        fi
        ;;
    esac
  '';
  waybarHdr = {
    exec = "${hdrControl} status";
    on-click = "${hdrControl} toggle";
    interval = 2;
    exec-on-event = true;
    hide-empty-text = true;
    return-type = "json";
  };

  # Hidden while the running kernel is the one that would boot next; shown
  # (and click-to-reboot) after a rebuild installed a different kernel.
  waybarPendingKernel = {
    exec = "${lib.getExe pkgs.pending-kernel} --waybar";
    on-click = "${confirmKernelReboot}";
    interval = 60;
    hide-empty-text = true;
    return-type = "json";
  };

  reloadWaybar = pkgs.writeShellScriptBin "reload-waybar" ''
    set -euo pipefail
    exec ${lib.getExe' pkgs.procps "pkill"} --signal USR2 --euid "$EUID" --exact '(waybar|\.waybar-wrapped)'
  '';
  reloadWaybarCommand = lib.getExe reloadWaybar;

  waybarStatsBin = pkgs.runCommandCC "waybar-system-stats" {
    nativeBuildInputs = [pkgs.rustc];
    NMCLI = lib.getExe' pkgs.networkmanager "nmcli";
    WAYBAR_STATS_TIMEOUT = lib.getExe' pkgs.coreutils "timeout";
  } ''
    set -euo pipefail
    mkdir -p "$out/bin"
    rustc --edition=2021 -C opt-level=2 -C strip=symbols \
      ${./waybar-system-stats.rs} -o "$out/bin/waybar-system-stats"
  '';
  waybarStats = let
    signal = 8;
    command = lib.getExe' waybarStatsBin "waybar-system-stats";
    cycle = direction: "${command} ${direction} && ${lib.getExe' pkgs.procps "pkill"} --signal RTMIN+${toString signal} --require-handler --euid \"$USER\" --exact '(waybar|\\.waybar-wrapped)'";
  in {
    inherit signal;
    exec = command;
    interval = 3;
    return-type = "json";
    escape = true;
    exec-on-event = false;
    on-click = cycle "next";
    on-scroll-up = cycle "next";
    on-scroll-down = cycle "previous";
  };

  # Waybar's built-in calendar only supports single-month and full-year views.
  waybarCalendarBin = let
    glibLibDir = "${lib.getLib pkgs.glib}/lib";
  in pkgs.writers.writeRustBin "waybar-calendar" {
    rustcArgs = [
      "--edition=2021"
      "-C"
      "opt-level=2"
      "-L"
      "native=${glibLibDir}"
      "-C"
      "link-arg=-Wl,-rpath,${glibLibDir}"
    ];
  } (builtins.readFile ./waybar-calendar.rs);
  waybarDate = {
    exec = lib.getExe' waybarCalendarBin "waybar-calendar";
    interval = 60;
    return-type = "json";
  };
  waybarBluetooth = {
    format = "";
    format-connected = "󰂱";
    format-off = "󰂲";
    format-disabled = "󰂲";
    format-no-controller = "";
    tooltip-format = "Bluetooth: {status}";
    tooltip-format-on = "Bluetooth on · no devices connected";
    tooltip-format-connected = "Bluetooth connected\n{device_enumerate}";
    tooltip-format-enumerate-connected = "{device_alias}";
    on-click = bluetoothManager;
  };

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
  confirmKernelReboot = pkgs.writeShellScript "confirm-kernel-reboot" ''
    set -euo pipefail
    choice="$(printf '%s\n' 'Cancel' 'Reboot now' |
      ${tofi} ${tofi-flags} --prompt-text='Reboot to finish kernel update? ')" || exit 0
    [[ "$choice" == 'Reboot now' ]] || exit 0

    if ! error="$(${lib.getExe' pkgs.systemd "systemctl"} reboot 2>&1)"; then
      ${lib.getExe' pkgs.libnotify "notify-send"} --urgency=critical 'Could not reboot' "$error"
      exit 1
    fi
  '';
  focusedBrightness = pkgs.writeShellScript "focused-brightness" ''
    set -euo pipefail
    output="$(${swaymsg} -rt get_outputs | ${lib.getExe pkgs.jq} -er '.[] | select(.active and .focused) | .name')"

    case "$output" in
      eDP-*|LVDS-*|DSI-*) exec ${swayosd} --monitor "$output" --brightness "$1$2" ;;
    esac

    # Use the focused connector's DDC bus, even if the same monitor is
    # connected over more than one input or its bus number changes.
    for connector in /sys/class/drm/card*-"$output"; do
      [[ -L "$connector/ddc" && $(<"$connector/status") == connected ]] || continue
      bus="$(readlink -- "$connector/ddc")"
      bus="''${bus##*/}"
      [[ "$bus" =~ ^i2c-([0-9]+)$ ]] || continue
      ddc=(${lib.getExe pkgs.ddcutil} --bus "''${BASH_REMATCH[1]}")
      "''${ddc[@]}" setvcp 10 "$1" "$2"

      # Show the monitor's actual brightness after clamping or rounding.
      level="$("''${ddc[@]}" --terse getvcp 10)"
      if [[ "$level" =~ ^VCP[[:blank:]]+10[[:blank:]]+C[[:blank:]]+([0-9]+)[[:blank:]]+([0-9]+)$ ]]; then
        current=$((10#''${BASH_REMATCH[1]}))
        maximum=$((10#''${BASH_REMATCH[2]}))
        if (( maximum > 0 && current <= maximum )); then
          percent=$(((100 * current + maximum / 2) / maximum))
          printf -v progress '%d.%02d' "$((percent / 100))" "$((percent % 100))"
          exec ${swayosd} --monitor "$output" --custom-icon display-brightness-symbolic \
            --custom-progress "$progress" --custom-progress-text "$percent%"
        fi
      fi
      printf 'Unexpected DDC/CI brightness for %s: %s\n' "$output" "$level" >&2
      exit 1
    done

    printf 'No DDC/CI bus for focused output %s\n' "$output" >&2
    exit 1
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
  xdg.dataFile."icons/hicolor/scalable/actions/emblem-default-symbolic.svg".source =
    "${pkgs.adwaita-icon-theme}/share/icons/Adwaita/symbolic/actions/object-select-symbolic.svg";

  xdg.configFile."waybar/config.jsonc".source = pkgs.runCommand "waybar-config.jsonc" {} ''
    substitute ${pkgs.waybar}/etc/xdg/waybar/config.jsonc "$out" \
      --replace-fail '        "mpd",
    ' "" \
      --replace-fail '        "idle_inhibitor",' '        "image#sleep-mode",' \
      --replace-fail '    "idle_inhibitor": {
            "format": "{icon}",
            "format-icons": {
                "activated": "",
                "deactivated": ""
            }
        },
    ' "" \
      --replace-fail '"network",' '"custom/system-stats",' \
      --replace-fail '        "cpu",
            "memory",' "" \
      --replace-fail '"temperature",' '// "temperature",' \
      --replace-fail '"tray",
            "custom/power"' '"bluetooth",
            "custom/night-light",
            "custom/hdr",
            "custom/pending-kernel",
            "tray"' \
      --replace-fail '"clock",' '"custom/date",
            "clock#time",' \
      --replace-fail '"clock": {
            // "timezone": "America/New_York",
            "tooltip-format": "<big>{:%Y %B}</big>\n<tt><small>{calendar}</small></tt>",
            "format-alt": "{:%Y-%m-%d}"
        },' '"clock#time": {"format": "{:%H:%M}", "tooltip": false},' \
      --replace-fail '// Modules configuration' ${lib.escapeShellArg ''
      // Modules configuration
      "bluetooth": ${builtins.toJSON waybarBluetooth},
      "custom/date": ${builtins.toJSON waybarDate},
      "custom/hdr": ${builtins.toJSON waybarHdr},
      "custom/night-light": ${builtins.toJSON waybarNightLight},
      "custom/pending-kernel": ${builtins.toJSON waybarPendingKernel},
      "custom/system-stats": ${builtins.toJSON waybarStats},
      "image#sleep-mode": ${builtins.toJSON sleepControl},''}

    # Keep the CPU package sensor independent of the boot-dependent hwmon number.
    # --replace-fail '"temperature": {' '"temperature": {
    #       "hwmon-path-abs": "/sys/devices/platform/coretemp.0/hwmon",
    #       "input-filename": "temp1_input",'
  '';

  xdg.configFile."waybar/style.css".text = ''
    @import url("${pkgs.waybar}/etc/xdg/waybar/style.css");

    window#waybar {
      border-bottom: none;
    }

    #custom-date {
      padding: 0 10px;
      color: #ffffff;
      background-color: #64727d;
    }

    #custom-system-stats {
      padding: 0 10px;
      color: #ffffff;
      background-color: #2980b9;
    }

    #custom-system-stats.disconnected { background-color: #f53c3c; }
    #custom-system-stats.cpu { background-color: #2ecc71; color: #000000; }
    #custom-system-stats.ram { background-color: #9b59b6; }

    #bluetooth, #custom-night-light, #custom-hdr { padding: 0 8px; }

    #custom-pending-kernel {
      padding: 0 10px;
      color: #ffffff;
      background-color: #e67e22;
    }

    #image.sleep-mode {
      padding: 0 10px;
      background-color: #2d3436;
    }

    * {
      /* The stock config uses both Nerd Fonts and Font Awesome 5 glyphs. */
      font-family: "DejaVu Sans", "JetBrainsMono Nerd Font", "Font Awesome 5 Free Solid", sans-serif;
    }
  '';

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
      # Keep the inhibitor alive until the locker exits on unlock.
      "Lock screen" = "${lib.getExe' pkgs.systemd "systemd-inhibit"} --what=sleep --mode=block --who='Lock screen' --why='Keep Sway awake while manually locked' ${lockScreen}";
    };
  };

  programs.tofi.enable = true;

  # Tofi uses directory mtimes to invalidate its app list. Nix profile switches
  # can change the desktop entries without changing those mtimes, so clear
  # the app-list cache at activation and leave launch history intact.
  home.activation.invalidateTofiDrunCache = lib.hm.dag.entryAfter ["writeBoundary"] ''
    run rm -f -- ${lib.escapeShellArg "${config.xdg.cacheHome}/tofi-drun"}
  '';

  fonts.fontconfig.enable = true;
  programs.foot = {
    enable = true;
    settings.main.font = "JetBrainsMono Nerd Font Mono:size=11";
  };

  wayland.windowManager.sway.systemd.xdgAutostart = true;

  services.swayidle = let
    suspend = pkgs.writeShellScript "suspend-if-allowed" ''
      set -euo pipefail
      if ! ${sleepInhibited}; then
        exec ${lib.getExe' pkgs.systemd "systemctl"} suspend
      fi
    '';
    suspendOnBattery = pkgs.writeShellScript "suspend-on-battery" ''
      set -euo pipefail
      if read -r online < /sys/class/power_supply/ADP1/online && [[ "$online" == 0 ]]; then
        exec ${suspend}
      fi
    '';
  in {
    enable = true;
    timeouts = [
      {
        timeout = 300;
        command = "if ! ${displayInhibited}; then ${swaylock} -f -c 000000; fi";
      }
      {
        timeout = 600;
        command = "if ! ${displayInhibited}; then ${swaymsg} \"output * power off\"; ${suspendOnBattery}; fi";
        resumeCommand = "${swaymsg} \"output * power on\"";
      }
      {
        # Also covers unplugging after the battery timeout has already passed.
        timeout = 3600;
        command = "${suspend}";
      }
    ];
    events = {
      before-sleep = "${swaylock} -f -c 000000";
    };
  };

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

  # The Dell can report both HDMI and DisplayPort at once. Kanshi needs a
  # profile that accounts for every connected output, even disabled ones.
  services.kanshi = {
    enable = true;
    settings =
      map (dock: {
        profile = {
          name = dock.name;
          outputs = [
            {
              criteria = dock.criteria;
              status = "enable";
              mode = "3840x2160@120Hz";
              scale = 2.0;
              # VRR caused rapid brightness flicker on the Dell U2725QE at 4K/120 Hz.
              adaptiveSync = false;
              position = "0,0";
            }
            {
              criteria = "eDP-1";
              status = "disable";
            }
          ] ++ dock.extraOutputs;
        };
      }) [
        {
          name = "dell-u2725qe-dual-input";
          criteria = "DP-1";
          extraOutputs = [
            {
              criteria = dell;
              status = "disable";
            }
          ];
        }
        {
          name = "dell-u2725qe";
          criteria = "DP-1";
          extraOutputs = [];
        }
      ]
      ++ [
        {
          profile = {
            name = "internal-with-dell-hdmi";
            outputs = [
              {
                criteria = "eDP-1";
                status = "enable";
                scale = 1.0;
                position = "0,0";
              }
              {
                criteria = dell;
                status = "disable";
              }
            ];
          };
        }
        {
          profile = {
            name = "internal";
            outputs = [
              {
                criteria = "eDP-1";
                status = "enable";
                mode = "1920x1080@60Hz";
                scale = 1.0;
                position = "0,0";
              }
            ];
          };
        }
      ];
  };

  wayland.windowManager.sway.enable = true;

  systemd.user.services.captive-portal = let
    nmcli = lib.getExe' pkgs.networkmanager "nmcli";
    monitor = pkgs.writeShellScript "captive-portal-monitor" ''
      set -euo pipefail
      export LC_ALL=C

      in_portal=false
      update() {
        if [[ "$1" == portal ]]; then
          if ! "$in_portal"; then
            ${lib.getExe' pkgs.xdg-utils "xdg-open"} http://neverssl.com/ </dev/null &
          fi
          in_portal=true
        else
          in_portal=false
        fi
      }

      {
        # Also handle Wi-Fi that was already connected before Sway started.
        update "$(${nmcli} networking connectivity || true)"
        while IFS= read -r line; do
          case "$line" in
            "Connectivity is now "*)
              update "$(${nmcli} networking connectivity || true)"
              ;;
          esac
        done
      } < <(${nmcli} --colors no monitor)
    '';
  in {
    Unit = {
      Description = "Open captive portal login in the default browser";
      PartOf = ["sway-session.target"];
      ConditionEnvironment = "WAYLAND_DISPLAY";
    };
    Service = {
      ExecStart = "${monitor}";
      Restart = "always";
      RestartSec = 5;
    };
    Install.WantedBy = ["sway-session.target"];
  };

  systemd.user.services."waybar-keep-awake@" = {
    Unit = {
      Description = "Waybar sleep inhibitor (%i)";
      PartOf = ["sway-session.target"];
    };
    Service = {
      Type = "notify";
      NotifyAccess = "all";
      ExecStart = "${startSleepInhibitor}";
    };
  };

  systemd.user.services.wlsunset = {
    Unit = {
      Description = "Scheduled Wayland night light";
      PartOf = ["sway-session.target"];
      ConditionEnvironment = "WAYLAND_DISPLAY";
    };
    Service = {
      Type = "exec";
      # Keep the existing Berlin sunrise/sunset schedule without GeoClue.
      ExecStart = "${lib.getExe pkgs.wlsunset} -l 52.5 -L 13.4 -T 6500 -t 4500";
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
      {command = sway-audio-idle-inhibit;}
    ];

    output = {
      eDP-1 = {
        scale = "1.0";
        adaptive_sync = "on";
        position = "0 0";
      };
      ${dell} = {
        color_profile = "icc ${dellDisplayP3Profile}";
        hdr = "off";
        render_bit_depth = "10";
      };
    };

    input = {
      "type:touchpad" = {
        accel_profile = "adaptive";
        tap = "enabled";
        natural_scroll = "enabled";
      };

      "type:keyboard" = {
        xkb_layout = "us,ru";
        xkb_options = "grp:alt_space_toggle,caps:escape,compose:ralt";
      };

      "13364:2616:Keychron_Keychron_K3_Max".xkb_file = "${keychronKeymap}";
      "13364:2616:Keychron_Keychron_K3_Max_Keyboard".xkb_file = "${keychronKeymap}";
      "13364:53296:Keychron__Keychron_Link__Keyboard".xkb_file = "${keychronKeymap}";
    };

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

  wayland.windowManager.sway.extraConfig = ''
    font pango:DejaVu Sans 10
    seat seat0 xcursor_theme Adwaita 24
    # XWayland has one global scale: follow the active output (2x docked, 1x undocked).
    xwayland_scale_command ${setXwaylandDpi}
    xwayland_scaling auto
    # Reloading Sway resets the outputs even when the Kanshi profile hasn't changed.
    exec_always ${pkgs.systemd}/bin/systemctl --user try-restart kanshi.service
    bindsym --inhibited Mod1+c exec ${wl-copy}
    bindsym --inhibited Mod1+v exec ${wl-paste}

    bindsym --locked --no-repeat XF86AudioPlay exec ${playerctl} play-pause
    bindsym --locked --no-repeat XF86AudioPause exec ${playerctl} pause
    bindsym --locked --no-repeat XF86AudioPrev exec ${playerctl} previous
    bindsym --locked --no-repeat XF86AudioNext exec ${playerctl} next
    bindsym --locked --no-repeat XF86AudioStop exec ${playerctl} stop
    bindsym --no-repeat ${modifier}+F10 exec ${playerctl} previous
    bindsym --no-repeat ${modifier}+F11 exec ${playerctl} play-pause
    bindsym --no-repeat ${modifier}+F12 exec ${playerctl} next
  '';

  wayland.windowManager.sway.config.keybindings = lib.mkOptionDefault {
    "${modifier}+T" = "exec ${termWithName} floating-term";
    "${modifier}+space" = "exec ${tofi}-drun --drun-launch=true ${tofi-flags}";

    "print" = "exec ${grim} - | ${wl-copy}";
    "Shift+print" = "exec ${grim} -g \"\$(${slurp})\" - | ${wl-copy}";

    "XF86AudioRaiseVolume" = "exec ${swayosd} --output-volume +1";
    "XF86AudioLowerVolume" = "exec ${swayosd} --output-volume -1";
    "XF86AudioMute" = "exec ${swayosd} --output-volume mute-toggle";
    "XF86AudioMicMute" = "exec ${swayosd} --input-volume mute-toggle";

    "XF86MonBrightnessDown" = "exec ${focusedBrightness} - 5";
    "XF86MonBrightnessUp" = "exec ${focusedBrightness} + 5";

    "Ctrl+${modifier}+h" = "move workspace to output left";
    "Ctrl+${modifier}+l" = "move workspace to output right";
    "Ctrl+${modifier}+j" = "move workspace to output down";
    "Ctrl+${modifier}+k" = "move workspace to output up";
  };
}
