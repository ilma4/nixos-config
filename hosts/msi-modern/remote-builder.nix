{
  config,
  constants,
  ...
}: let
  user = constants.msi-modern-builder-user;
in {
  users.groups.${user} = {};
  users.users.${user} = {
    isSystemUser = true;
    group = user;
    useDefaultShell = true;
    openssh.authorizedKeys.keys = [
      ''restrict,from="${constants.nas.lan-ip}",command="${config.nix.package}/bin/nix-daemon --stdio" ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBE1SVAys5nreKpnn/YBq/uekL272sCkoK4Nvyb698KPg/BRehSphJD0TjzkpkjyAid9ZniKMGbiR38itTzHMy7X+YS8poXLJFRecSE01PN66d/x937sHcY9ey8+gu+BJ4A== nas-to-msi-modern-nix-builder''
    ];
  };

  # Trusted Nix clients are effectively root; only the NAS's dedicated LAN key
  # can SSH as this account, and it can only start the Nix daemon protocol.
  nix.settings.trusted-users = [user];
}
