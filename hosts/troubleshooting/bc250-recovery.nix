{
  config,
  constants,
  lib,
  ...
}: let
  recovery = constants.bc250.recovery-ssh;
  hostKey = "${recovery.mount-point}/ssh_host_ecdsa_key";
in {
  networking.hostName = lib.mkForce recovery.alias;
  # Lets the receiver verify this image's pin against the provisioned key.
  boot.kernelParams = ["i4.bc250-recovery-ssh=${builtins.hashString "sha256" recovery.host-public-key}"];

  # The upstream live-media module overrides normal fileSystems definitions.
  lib.isoFileSystems.${recovery.mount-point} = {
    device = "/dev/disk/by-partuuid/${recovery.partition-uuid}";
    fsType = "ext4";
    noCheck = true;
    options = ["ro" "noload" "nosuid" "nodev" "noexec" "nofail" "x-systemd.device-timeout=5s"];
  };

  services.openssh = {
    generateHostKeys = false;
    hostKeys = [
      {
        type = "ecdsa";
        path = hostKey;
      }
    ];
  };

  systemd.services.sshd = {
    # Keep local recovery usable even when the key disk is gone, but never
    # start SSH without its pinned identity.
    unitConfig.RequiresMountsFor = recovery.mount-point;
    preStart = ''
      set -euo pipefail
      actual=$(${lib.getExe' config.services.openssh.package "ssh-keygen"} -y -f ${lib.escapeShellArg hostKey})
      read -r algorithm blob _ <<< "$actual"
      if [[ "$algorithm $blob" != ${lib.escapeShellArg recovery.host-public-key} ]]; then
        echo 'BC250 recovery host key does not match the pinned public key' >&2
        exit 1
      fi
    '';
  };
}
