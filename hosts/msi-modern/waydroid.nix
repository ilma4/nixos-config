{
  config,
  pkgs,
  ...
}: let
  swipesScript = "${config.home.homeDirectory}/.local/bin/waydroid-evolution-swipes";

  # Waydroid's host client only reliably applies the size the compositor
  # sent for the initial/maximized window. Fullscreening from a smaller
  # window leaves a stale buffer behind (a black band at the top, with
  # content cut off), even though `wm size` already reports the new size.
  # Pin the Android display to the fullscreen logical resolution so the
  # surface is always rendered at 3840x2160 (logical size x output scale
  # 2) and Sway only ever scales it down when windowed. The properties
  # are stored in Android's persist.* store, so they survive reboots;
  # this service re-applies them after login as a safety net (for
  # example after `waydroid init`). Requires one session restart to
  # take effect after first applying.
  setDisplayProps = pkgs.writeShellScript "waydroid-set-display-props" ''
    set -euo pipefail
    for attempt in $(seq 1 12); do
      if waydroid prop set persist.waydroid.width 1920 2>/dev/null &&
         waydroid prop set persist.waydroid.height 1080 2>/dev/null &&
         [[ "$(waydroid prop get persist.waydroid.width 2>/dev/null || true)" == 1920 ]] &&
         [[ "$(waydroid prop get persist.waydroid.height 2>/dev/null || true)" == 1080 ]]; then
        echo "Waydroid display pinned to 1920x1080 (logical)"
        exit 0
      fi
      sleep 5
    done
    echo "Waydroid session not reachable yet; display props not applied" >&2
  '';
in {
  home.file.".local/bin/waydroid-evolution-swipes" = {
    source = ./waydroid-evolution-swipes.py;
    executable = true;
  };

  systemd.user.services.waydroid-evolution-swipes = {
    Unit = {
      Description = "Arrow-key touch swipes for Waydroid Evolution";
      PartOf = ["sway-session.target"];
      ConditionEnvironment = "WAYLAND_DISPLAY";
    };
    Service = {
      ExecStart = swipesScript;
      Restart = "on-failure";
      RestartSec = 2;
    };
    Install.WantedBy = ["sway-session.target"];
  };

  systemd.user.services.waydroid-props = {
    Unit = {
      Description = "Pin Waydroid display to the fullscreen resolution";
      PartOf = ["sway-session.target"];
    };
    Service = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = setDisplayProps;
    };
    Install.WantedBy = ["sway-session.target"];
  };
}
