{lib, pkgs, ...}: {
  # Reboot daily at 02:00 only when the next boot would use a different
  # kernel than the one running (see pkgs.pending-kernel). 02:00 precedes
  # the 04:00 backups, and the check never reboots on an unknown status.
  environment.systemPackages = [pkgs.pending-kernel];

  systemd.services.pending-kernel-reboot = {
    description = "Reboot if a newer kernel is installed than the one running";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${lib.getExe pkgs.pending-kernel} reboot-if-pending";
    };
  };

  systemd.timers.pending-kernel-reboot = {
    description = "Check for a pending kernel upgrade daily at 02:00";
    wantedBy = ["timers.target"];
    timerConfig = {
      OnCalendar = "*-*-* 02:00:00";
      Persistent = true;
    };
  };
}
