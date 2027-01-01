{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) swaymsg displayInhibited sleepInhibited;
  swaylock = "${pkgs.swaylock}/bin/swaylock";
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
in {
  # Keep the inhibitor alive until the locker exits on unlock.
  top-commands.commands = lib.mkOptionDefault {
    "Lock screen" = "${lib.getExe' pkgs.systemd "systemd-inhibit"} --what=sleep --mode=block --who='Lock screen' --why='Keep Sway awake while manually locked' ${lockScreen}";
  };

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
}
