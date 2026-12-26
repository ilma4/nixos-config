{
  config,
  constants,
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: let
  gitUser =
    lib.attrByPath ["programs" "git" "settings" "user"] {
      name = "Ilia Malakhov";
      email = "ilya.malakhov4@gmail.com";
    }
    config;
  jjUserName = lib.attrByPath ["name"] "Ilia Malakhov" gitUser;
  jjUserEmail = lib.attrByPath ["email"] "ilya.malakhov4@gmail.com" gitUser;
  jjAllowedSignersFile = pkgs.writeText "jj-allowed-signers" (
    lib.concatMapStrings (key: "${jjUserEmail} ${key}\n") constants.github-pub-keys
  );
  jjProfileConfig = ''
    [user]
    name = ${builtins.toJSON jjUserName}
    email = ${builtins.toJSON jjUserEmail}
  '';
  # Keep the SSH signing block in work profiles as comments until the
  # work-specific signing key is supplied. Personal profiles keep it active.
  jjSigningConfigPrefix = lib.optionalString (!config.i4.personal.enable) "# ";
  jjSigningConfig = ''
    ${jjSigningConfigPrefix}[signing]
    ${jjSigningConfigPrefix}backend = "ssh"
    ${jjSigningConfigPrefix}behavior = "drop"
    ${jjSigningConfigPrefix}key = ${builtins.toJSON config.i4.dev.jjSigningKey}
    ${jjSigningConfigPrefix}backends.ssh.program = "${lib.getExe' pkgs.openssh "ssh-keygen"}"
    ${jjSigningConfigPrefix}backends.ssh.allowed-signers = "${jjAllowedSignersFile}"
  '';
  rebuildWithSnapshot = pkgs.writeShellScript "nix-rebuild-with-snapshot" (builtins.readFile ../scripts/nix-rebuild.sh);
  i4UpdateHostScript = pkgs.writeShellScriptBin "i4-update-host" ''
    set -euo pipefail
    export PATH="${lib.makeBinPath [pkgs.coreutils config.programs.git.package pkgs.rsync]}:$PATH"
    export I4_REBUILD_WITH_SNAPSHOT=${rebuildWithSnapshot}
    ${builtins.readFile ../scripts/i4-update-host.sh}
  '';
  i4UpdateHostZshCompletion = pkgs.writeTextFile {
    name = "i4-update-host-zsh-completion";
    destination = "/share/zsh/site-functions/_i4-update-host";
    text = builtins.readFile ../scripts/completions/_i4-update-host;
  };
  i4UpdateHost = pkgs.symlinkJoin {
    name = "i4-update-host";
    paths = [i4UpdateHostScript i4UpdateHostZshCompletion];
  };
  deployAllZshCompletion = pkgs.writeTextFile {
    name = "deploy-all-zsh-completion";
    destination = "/share/zsh/site-functions/_deploy-all.py";
    text = builtins.readFile ../scripts/completions/_deploy-all.py;
  };
  jjSyncBranchesZshCompletion = pkgs.writeTextFile {
    name = "jj-sync-branches-zsh-completion";
    destination = "/share/zsh/site-functions/_jj-sync-branches";
    text = builtins.readFile ../scripts/completions/_jj-sync-branches;
  };
  jjsyncScript = pkgs.writeShellScriptBin "jjsync" (builtins.readFile ../scripts/jjsync);
  jjsyncZshCompletion = pkgs.writeTextFile {
    name = "jjsync-zsh-completion";
    destination = "/share/zsh/site-functions/_jjsync";
    text = builtins.readFile ../scripts/completions/_jjsync;
  };
  jjsync = pkgs.symlinkJoin {
    name = "jjsync";
    paths = [jjsyncScript jjsyncZshCompletion];
  };
  gitBreakLockPackage = pkgs.writeShellScriptBin "git-break-lock" (
    builtins.replaceStrings ["@lsof@"] ["${lib.getExe pkgs.lsof}"] (builtins.readFile ../scripts/git-break-lock.sh)
  );
  # Keep autoenv's varstash helper next to the copied source: autoenv loads it
  # relative to its own source path. The adjacent .zwc is picked up by zsh when
  # this file is sourced.
  zshAutoenvInitSnippet = pkgs.runCommandLocal "i4-zsh-autoenv-init" {} ''
    set -euo pipefail
    mkdir -p "$out/lib"
    cp ${pkgs.zsh-autoenv}/share/zsh-autoenv/autoenv.zsh "$out/autoenv.zsh"
    cp ${pkgs.zsh-autoenv}/share/zsh-autoenv/lib/varstash "$out/lib/varstash"
    ${lib.getExe pkgs.zsh} -fc "zcompile -R -- '$out/autoenv.zsh.zwc' '$out/autoenv.zsh'"
  '';
in {
  imports = [
    ./antigravity-cli.nix
    ./coding-agents.nix
    ./herdr.nix
  ];

  options.i4.dev = {
    enable = lib.mkEnableOption "development tools";

    jjSigningKey = lib.mkOption {
      type = lib.types.str;
      default = builtins.head constants.github-pub-keys;
      description = "SSH public key to use for Jujutsu commit signing";
    };

    androidTools = lib.mkOption {
      type = lib.types.bool;
      default = config.i4.dev.enable;
      description = "Install Android platform tools (adb and fastboot)";
    };

    podman = lib.mkOption {
      type = lib.types.bool;
      default = config.i4.dev.enable;
      description = "Install container development tools";
    };

    nix = {
      enable = lib.mkEnableOption "Nix development tools (nixd, nil, alejandra, sops, i4-update-host)";
    };

    rust = lib.mkOption {
      type = lib.types.bool;
      default = config.i4.dev.enable;
      description = "Install Rust development tools";
    };

    rustOfflineDocs = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Include offline documentation in the Rust toolchain";
    };

    zshAutoenv = lib.mkOption {
      type = lib.types.bool;
      default = config.i4.dev.enable;
      description = "Enable zsh autoenv";
    };
  };

  config = lib.mkIf (config.i4.dev.enable && (config ? home)) {
    i4.coding-agents.enable = lib.mkDefault true;
    i4.pi.enable = lib.mkDefault true;

    home.packages =
      with pkgs;
        [
          pkgs-unstable.jujutsu
          pkgs-unstable.jjui
          jjSyncBranchesZshCompletion
          jjsync

          # tex-fmt # latex formatting
        ]
        ++ lib.optional config.i4.dev.androidTools android-tools
        ++ lib.optionals config.i4.dev.podman [
          docker # docker cli
          podman # podman cli
          podman-compose # podman-compose is not bundled with podman
        ]
        # Nix tooling is opt-in: not every machine needs to edit nix code.
        ++ lib.optionals config.i4.dev.nix.enable [
          nixd
          nil
          alejandra
          sops
          i4UpdateHost
          deployAllZshCompletion
        ]
        ++ [
          gh
          gh-temp
          nodejs
          bun
          uv
          python3Packages.huggingface-hub
        ]
        ++ lib.optional config.i4.dev.rust (let
          toolchain = pkgs.rust-bin.stable.latest;
          # rust-overlay can add extensions but cannot subtract a component.
          # Derive the difference from the manifest instead of listing tools.
          profiles = toolchain._manifest.profiles;
        in
          if config.i4.dev.rustOfflineDocs
          then toolchain.default.override {extensions = ["rust-src"];}
          else toolchain.minimal.override {
            extensions = ["rust-src"] ++ lib.subtractLists (profiles.minimal ++ ["rust-docs"]) profiles.default;
            enableLibsecret = pkgs.stdenv.hostPlatform.isLinux;
          })
        ++ lib.optional pkgs.stdenv.hostPlatform.isDarwin pkgs.darwin.libiconv
      # TODO: this is a workaround I don't remember for which
      # (lib.mkIf isNotNixOS pkgs-unstable.bazelisk)
      # (lib.mkIf isNotNixOS (pkgs.writeShellScriptBin "bazel" "exec ${pkgs.bazelisk}/bin/bazelisk \"$@\""))
      ;

    home.shellAliases = lib.mkIf (pkgs.stdenv.hostPlatform.isDarwin && config.i4.coding-agents.enable) {
      claude = "$HOME/.local/bin/claude --dangerously-skip-permissions";
    };

    programs.zsh.shellAliases = {
      # bazel = lib.mkIf isNotNixOS "${pkgs.bazelisk}/bin/bazelisk";
      gw = "./gradlew";
    };

    programs.direnv = lib.mkDefault {
      enable = true;
      enableBashIntegration = true;
      # zsh hook is precomputed into direnvHookSnippet (home/zsh.nix) and
      # sourced from initContent there, so Home Manager must not also emit its
      # own `eval "$(direnv hook zsh)"` (that forks direnv on every zsh startup).
      # Bash integration is left enabled and untouched.
      enableZshIntegration = false;
      nix-direnv.enable = true;
    };

    programs.zsh.initContent = lib.mkIf config.i4.dev.zshAutoenv (lib.mkOrder 600 ''
      source ${zshAutoenvInitSnippet}/autoenv.zsh
    '');

    programs.bash.enable = true;

    home.file = {
      ".bazelrc".text = ''
        common --disk_cache=${config.home.homeDirectory}/.cache/bazel-disk
      '';
      ".ideavimrc".source = ../dotfiles/ideavimrc;
    };

    xdg.configFile."jj/config.toml".source = ../dotfiles/jj/config.toml;
    xdg.configFile."jj/conf.d/10-profile.toml".text = jjProfileConfig;
    xdg.configFile."jj/conf.d/20-signing.toml".text = jjSigningConfig;

    home.sessionPath =
      ["$HOME/.local/bin"]
      ++ (
        if pkgs.stdenv.hostPlatform.isDarwin
        then ["$HOME/Library/Application Support/JetBrains/Toolbox/scripts"]
        else []
      );

    # also check `work.nix` for work-specific options
    programs.git = {
      settings = {
        alias = {
          break-lock = "!${lib.getExe gitBreakLockPackage}";
          fetch-once = "!f() { git fetch origin +refs/heads/$1:refs/remotes/origin/$1; }; f";
          push-force-safe = "push --force-with-lease --force-if-includes";
          flush-status-cache = "!git -c core.untrackedCache=false status; git status";
          nuke = "!git reset --hard && git clean -fdx"; # clean everything
        };
      };

      ignores = [
        ".idea/inspectionProfiles/"
        ".idea/runConfigurations/"
        ".idea/workspace.xml"
        ".claude/settings.local.json"
      ];

      lfs.enable = true;
    };

    # xdg.configFile."git/ignore".force = true;

    home.sessionVariables = {
      LIBRARY_PATH = "$LIBRARY_PATH:${config.home.profileDirectory}/lib";
    };
  };
}
