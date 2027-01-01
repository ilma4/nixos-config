{...}: {
  imports = [./hdd.nix ./ssd.nix ./standby.nix ./hdd-idle-guard.nix];

  services.btrfs.autoScrub.enable = true;
  services.smartd.extraOptions = ["--interval=86400"]; # run checks every 24 hours # TODO reset to default when switch to SSD
}
