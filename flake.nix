{
  description = "Configs for all my devices";

  inputs = {
    # Core Nixpkgs inputs
    nixpkgs.url = "github:nixos/nixpkgs/nixos-26.11";
    nixpkgs-darwin.url = "github:nixos/nixpkgs/nixpkgs-26.11";
    nixpkgs-unstable.url = "github:nixos/nixpkgs/nixos-unstable";

    # System-specific inputs
    microvm = {
      url = "github:microvm-nix/microvm.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nix-darwin = {
      url = "github:LnL7/nix-darwin/nix-darwin-26.11";
      inputs.nixpkgs.follows = "nixpkgs-darwin";
    };
    nixos-wsl = {
      url = "github:nix-community/NixOS-WSL/main";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    nixos-lima = {
      url = "github:nixos-lima/nixos-lima";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.nixpkgs-unstable.follows = "nixpkgs-unstable";
      inputs.nixos-generators.inputs.nixpkgs.follows = "nixpkgs";
    };

    disko = {
      url = "github:nix-community/disko/latest";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    # Home and user management
    home-manager = {
      url = "github:nix-community/home-manager/release-26.11";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    home-manager-darwin = {
      url = "github:nix-community/home-manager/release-26.11";
      inputs.nixpkgs.follows = "nixpkgs-darwin";
    };
    home-manager-unstable = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs-unstable";
    };

    # Security and secrets
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    sops-nix-darwin = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs-darwin";
    };

    # Development and tooling
    rust-overlay = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    rust-overlay-darwin = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs-darwin";
    };
    devshell = {
      url = "github:numtide/devshell";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-parts = {
      url = "github:hercules-ci/flake-parts";
      inputs.nixpkgs-lib.follows = "nixpkgs";
    };
    generate-go-sri = {
      url = "github:antifuchs/generate-go-sri";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.tailscale.follows = "tailscale";
    };
    tailscale = {
      url = "github:tailscale/tailscale";
      flake = false;
    };
    hoopsnake = {
      url = "github:boinkor-net/hoopsnake";
      inputs.devshell.follows = "devshell";
      inputs.flake-parts.follows = "flake-parts";
      inputs.generate-go-sri.follows = "generate-go-sri";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    yaml = {
      url = "github:milahu/nix-yaml";
      flake = false;
    };
  };

  outputs = inputs @ {
    self,
    nixpkgs,
    nixpkgs-darwin,
    nixpkgs-unstable,
    home-manager,
    nix-darwin,
    ...
  }: let
    # System aliases for readability
    systems = {
      x86-linux = "x86_64-linux";
      arm64-linux = "aarch64-linux";
      arm64-macos = "aarch64-darwin";
    };

    # Centralized package sets with common configuration
    mkPkgs = nixpkgsInput: system: overlays:
      import nixpkgsInput {
        inherit system;
        config.allowUnfree = true;
        inherit overlays;
      };

    # Common overlays
    commonOverlays = [
      inputs.rust-overlay.overlays.default
      (import ./overlays/dekit-overlay.nix)
      (_: prev: {gh-temp = prev.callPackage ./packages/gh-temp {};})
      (_: prev: {pending-kernel = prev.callPackage ./packages/pending-kernel {};})
      (import ./overlays/monitor-input-overlay.nix)
      (import ./overlays/paperless-mcp-overlay.nix)
      (import ./overlays/prometheus-smartctl-exporter-overlay.nix)
      (import ./overlays/restic-exporter-overlay.nix)
    ];

    darwinOverlays =
      commonOverlays
      ++ [
        (import ./overlays/darwin-signing-workaround-overlay.nix)
      ];

    # Centralized package sets
    pkgsSets = system: let
      isDarwin = nixpkgs.lib.hasSuffix "darwin" system;
      unstable = mkPkgs nixpkgs-unstable system [];
    in {
      inherit unstable;
      stable =
        if isDarwin
        then mkPkgs nixpkgs-darwin system darwinOverlays
        else mkPkgs nixpkgs system commonOverlays;
    };

    # Base special arguments shared across all configurations
    baseSpecialArgs = {
      inherit inputs;
    };

    builders = {
      nixos = nixpkgs.lib.nixosSystem;
      darwin = nix-darwin.lib.darwinSystem;
      home = home-manager.lib.homeManagerConfiguration;
    };

    baseModule = {
      nixos = ./modules/base.nix;
      # darwin = ./darwin-modules/base.nix;
      home = ./home/base.nix;
    };

    # workaround over home-manager using `extraSpecialArgs` instead of `specialArgs`
    mkSpecialArgs = type: extraArgs:
      if type == "home"
      then {extraSpecialArgs = extraArgs;}
      else {specialArgs = extraArgs;};
  in let
    mkAny = type: {
      system,
      module,
      extraSpecialArgs ? {},
    }: let
      pkgs = (pkgsSets system).stable;
      specialArgs = mkSpecialArgs type (
        baseSpecialArgs
        // {pkgs-unstable = (pkgsSets system).unstable;}
        // {constants = import ./constants.nix;}
        // {
          myLib = {
            secrets = ./secrets;
            yaml = {
              fromYaml = (import "${inputs.yaml}/from-yaml.nix") {lib = pkgs.lib;};
              toYaml = (import "${inputs.yaml}/to-yaml.nix") {lib = pkgs.lib;};
            };
            unifiedModules = let
              checkers = {
                isDarwin = type == "darwin";
                isNixos = type == "nixos";
                isHomeManager = type == "home";
                isLinux = type == "nixos" || type == "home";
              };
            in {
              inherit (checkers) isDarwin;
              enableForConfigurations = types: configuration:
                if builtins.any (x: checkers."${x}") types
                then configuration
                else {};
              inherit checkers;
            };
          };
        }
        // extraSpecialArgs
      );
    in
      builders.${type} ({
          inherit pkgs;
          modules = [
            baseModule.${type} or {}
            module
            ({lib, ...}: {
              options.flake-source = lib.mkOption {
                type = lib.types.nullOr lib.types.singleLineStr;
                description = "The source of the flake";
                example = "/home/user/flake-directory";
                default = null;
              };
              config = {};
            })
          ];
        }
        // specialArgs);

    mkNixosSystem = mkAny "nixos";
    mkDarwinSystem = mkAny "darwin";
    mkHomeConfig = mkAny "home";
  in {
    # use `nix run .#<package-name>` to run one of those packages
    # e.g. `nix run .#monitor-input`
    packages = builtins.listToAttrs (map (system: {
      name = system;
      value = let
        pkgs = (pkgsSets system).stable;
      in
        {
          inherit (pkgs) dekit gh-temp monitor-input paperless-mcp restic-exporter;
        }
        // pkgs.lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
          mallard-bot-image = (import ./projects/mallard-bot {inherit pkgs;}).image;
        }
        // pkgs.lib.optionalAttrs (system == systems.x86-linux) {
          troubleshooting-iso = self.nixosConfigurations.troubleshooting.config.system.build.isoImage;
          bc250-recovery-iso = self.nixosConfigurations.bc250-recovery.config.system.build.isoImage;
        };
    }) (builtins.attrValues systems));

    devShells = builtins.listToAttrs (map (system: {
      name = system;
      value = let
        pkgs = (pkgsSets system).stable;
        tailscaleTools = [pkgs.terraform pkgs.sops];
      in {
        mallard-bot = (import ./projects/mallard-bot {inherit pkgs;}).devShell;
        tailscale-terraform = pkgs.mkShell {
          packages = tailscaleTools ++ [pkgs.python3];
        };
        default = pkgs.mkShell {
          packages =
            [
              pkgs.jujutsu
              (pkgs.python3.withPackages (ps: [ps.pyyaml ps.ruamel-yaml]))
            ]
            ++ tailscaleTools;

          shellHook = ''
            export FLAKE_LOCATION="$PWD"
          '';
        };
      };
    }) (builtins.attrValues systems));

    checks.x86_64-linux.mail-archive = import ./tests/mail-archive.nix {
      pkgs = (pkgsSets systems.x86-linux).stable;
      constants = import ./constants.nix;
    };

    # NixOS Configurations
    nixosConfigurations = {
      # Keep the live image independent of the services and secrets in modules/base.nix.
      troubleshooting = builders.nixos {
        system = systems.x86-linux;
        specialArgs = {constants = import ./constants.nix;};
        modules = [./hosts/troubleshooting/iso.nix];
      };

      bc250-recovery = builders.nixos {
        system = systems.x86-linux;
        specialArgs = {constants = import ./constants.nix;};
        modules = [./hosts/troubleshooting/iso.nix ./hosts/troubleshooting/bc250-recovery.nix];
      };

      nas = mkNixosSystem {
        system = systems.x86-linux;
        module = ./hosts/nas/nas.nix;
      };

      openclaw = mkNixosSystem {
        system = systems.x86-linux;
        module = ./hosts/openclaw/openclaw.nix;
      };

      msi-modern = mkNixosSystem {
        system = systems.x86-linux;
        module = ./hosts/msi-modern/msi-modern.nix;
      };

      android-vm = nixpkgs-unstable.lib.nixosSystem {
        system = systems.arm64-linux;
        specialArgs = {
          inherit inputs;
          pkgs-unstable = (pkgsSets systems.arm64-linux).unstable;
          constants = import ./constants.nix;
        };
        modules = [
          inputs.nixos-lima.nixosModules.lima
          {
            nixpkgs.overlays = [
              (import ./overlays/dekit-overlay.nix)
              # Keep Git on stable even though the VM uses unstable NixOS.
              (_: _: {inherit ((pkgsSets systems.arm64-linux).stable) git;})
            ];
          }
          ./hosts/android-vm/android-vm.nix
        ];
      };
    };

    # Darwin Configurations
    darwinConfigurations = {
      quicksilver = mkDarwinSystem {
        system = systems.arm64-macos;
        module = ./hosts/quicksilver/quicksilver.nix;
      };
    };

    # Standalone Home Manager Configurations
    homeConfigurations = {};
  };
}
