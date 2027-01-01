{
  config,
  inputs,
  pkgs,
  ...
}: {
  imports = [
    inputs.home-manager.nixosModules.home-manager
    inputs.sops-nix.nixosModules.sops

    ./hardware.nix
    ./storage
    ./backup
    ./remote-builder.nix

    ../../modules/sops.nix
    ./notifications.nix
    ../../modules/docker-compose.nix
    ../../modules/ssh-tpm-host-key.nix
    ./samba.nix
    ./pending-kernel.nix
    ./networking.nix

    ../../modules/server.nix
    ./services.nix
  ];

  i4.swap.zswapEnable = true;
  i4.swap.swapEnable = true;
  i4.sops.enable = true;
  i4.initrd-ssh.enable = true;
  i4.deploy.enable = true;
  services.printing.enable = false;

  home-manager.users = {
    "ilma4" = import ./home.nix;
  };

  environment.pathsToLink = ["/share/zsh"];

  environment.systemPackages = with pkgs; [
    config.boot.kernelPackages.x86_energy_perf_policy
    hdparm
    smartmontools
  ];

  security.sudo.extraRules = [
    {
      users = [config.users.users.ilma4.name];
      commands = [
        {
          command = "ALL";
          options = ["NOPASSWD"];
        }
      ];
    }
  ];

  system.stateVersion = "24.05";
}
