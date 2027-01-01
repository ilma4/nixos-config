{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) bluetoothManager dell displayInhibited displayInhibitor swaymsg systemctl systemInhibitor tofi tofi-flags;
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
  in
    pkgs.writeShellScript "waybar-hdr" ''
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

  waybarStatsBin =
    pkgs.runCommandCC "waybar-system-stats" {
      nativeBuildInputs = [pkgs.rustc];
      NMCLI = lib.getExe' pkgs.networkmanager "nmcli";
      WAYBAR_STATS_TIMEOUT = lib.getExe' pkgs.coreutils "timeout";
    } ''
      set -euo pipefail
      mkdir -p "$out/bin"
      rustc --edition=2021 -C opt-level=2 -C strip=symbols \
        ${../waybar-system-stats.rs} -o "$out/bin/waybar-system-stats"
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
  in
    pkgs.writers.writeRustBin "waybar-calendar" {
      rustcArgs = [
        "--edition=2021"
        "-C"
        "opt-level=2"
        "-L"
        "native=${glibLibDir}"
        "-C"
        "link-arg=-Wl,-rpath,${glibLibDir}"
      ];
    } (builtins.readFile ../waybar-calendar.rs);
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
in {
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
}
