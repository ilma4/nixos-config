{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) grim slurp swaymsg termWithName tofi tofi-flags wl-copy;
  setXwaylandDpi = pkgs.writeShellScript "sway-set-xwayland-dpi" ''
    set -euo pipefail
    [[ -n "''${DISPLAY:-}" ]] || exit 0
    ${lib.getExe pkgs.gawk} -v scale="$SWAY_XWAYLAND_SCALE" 'BEGIN { printf "Xft.dpi: %.0f\n", 96 * scale }' |
      ${lib.getExe pkgs.xrdb} -quiet -merge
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
  modifier = config.wayland.windowManager.sway.config.modifier;
  wl-paste = "${pkgs.wl-clipboard}/bin/wl-paste";
  playerctl = lib.getExe' config.services.playerctld.package "playerctl";
  swayosd = "${pkgs.swayosd}/bin/swayosd-client";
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
in {
  wayland.windowManager.sway.config.input = {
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
