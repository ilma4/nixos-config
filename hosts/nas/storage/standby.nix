{
  constants,
  lib,
  pkgs,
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
in {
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
}
