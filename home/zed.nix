{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.i4.zed;
  isDarwin = pkgs.stdenv.hostPlatform.isDarwin;
  # `i4.dev.nix` lives in ./dev.nix, which is not guaranteed to be imported.
  nixToolsEnabled = lib.attrByPath ["i4" "dev" "nix" "enable"] false config;

  # Language servers that are intentionally not installed on Darwin (macOS).
  linuxOnlyLanguageServers = with pkgs; [
    basedpyright
    docker-language-server
    package-version-server
    sourcekit-lsp
    texlab
  ];

  nixLanguageServers = with pkgs; [
    nil
    nixd
  ];

  languageServers = with pkgs;
    [
      nodejs # zed might need node and npm anyway

      bash-language-server
      clang-tools # provides clangd
      dockerfile-language-server # provides docker-langserver
      # jdt-language-server
      # kotlin-lsp # TODO uncomment when added to nixpkgs
      # kotlin-language-server # do not add, obsolete. Use `kotlin-lsp` instead
      markdown-oxide
      ruff
      rust-analyzer
      tailwindcss-language-server
      taplo
      typescript
      typescript-language-server
      vtsls
      vscode-langservers-extracted
      yaml-language-server
    ]
    ++ lib.optionals (!isDarwin) linuxOnlyLanguageServers
    ++ lib.optionals nixToolsEnabled nixLanguageServers;

  # Formatters Zed invokes through PATH (see `prettierFormatter` below).
  formatters = with pkgs; [prettier];

  # `docker-compose` is intentionally absent from `auto_install_extensions`:
  # the extension is retired and unconditionally npm-installs its language
  # server, while the `dockerfile` extension already covers Docker Compose
  # through `docker-language-server` (above).
  #
  # Language servers this host does not install. Zed downloads the binary of the
  # extension's language server unless it is already in PATH, so extensions that
  # would pull one of these are skipped from `auto_install_extensions`.
  missingLanguageServers = with pkgs;
    lib.optionals isDarwin linuxOnlyLanguageServers
    ++ lib.optionals (!nixToolsEnabled) nixLanguageServers;
  extensionsByLanguageServer = {
    docker-language-server = ["dockerfile" "docker-compose"];
    nil = ["nix"];
    nixd = ["nix"];
    sourcekit-lsp = ["swift"];
    texlab = ["latex"];
  };
  blacklistedExtensions = lib.unique (
    lib.concatMap (server: extensionsByLanguageServer.${lib.getName server} or []) missingLanguageServers
  );

  # Zed's built-in Prettier integration only looks for Prettier in project
  # `node_modules` and otherwise npm-installs a default one into
  # `~/.local/share/zed/prettier`. Point the languages Prettier supports
  # natively at the Nix `prettier` instead, and disable the built-in
  # integration for the plugin-only languages (Astro, Java, PHP, Svelte, ...),
  # so Zed falls back to the language server and never downloads Prettier.
  # The eslint adapter never looks up a user-installed binary, so without an
  # explicit `binary` Zed downloads `vscode-eslint` from GitHub; the Nix
  # `vscode-langservers-extracted` package provides the same binary. Use
  # `/usr/bin/env` so the name is resolved through PATH — a bare relative
  # `path` is resolved against the buffer file and fails with ENOTDIR.
  # These depend only on `home.packages` below, so they always apply.
  prettierFormatter = {
    formatter.external = {
      command = "prettier";
      arguments = ["--stdin-filepath" "{buffer_path}"];
    };
    prettier.allowed = false;
  };
  prettierLanguages = [
    "CSS"
    "GraphQL"
    "HTML"
    "JavaScript"
    "JSON"
    "JSONC"
    "Markdown"
    "SCSS"
    "TSX"
    "TypeScript"
    "Vue.js"
    "YAML"
  ];
  prettierPluginLanguages = [
    "Astro"
    "Blade"
    "Java"
    "PHP"
    "Svelte"
    "Twig"
    "XML"
  ];
  nixSettings = {
    languages = lib.recursiveUpdate
      (lib.genAttrs prettierLanguages (_: prettierFormatter))
      (lib.genAttrs prettierPluginLanguages (_: {prettier.allowed = false;}));
    lsp.eslint.binary = {
      path = "/usr/bin/env";
      arguments = ["vscode-eslint-language-server" "--stdio"];
    };
  };

  # The dotfile holds everything that works without extra tooling; settings that
  # depend on Nix tooling are only merged in when it is actually installed, so
  # Zed never tries to download nil/nixd or run a missing formatter.
  baseSettings = builtins.fromJSON (builtins.readFile ../dotfiles/zed/settings.json);
  nixToolingSettings = {
    languages.Nix.formatter.external = {
      command = "alejandra";
      arguments = ["--quiet" "--"];
    };
    lsp = {
      nil.settings = {
        diagnostics.ignored = ["unused_binding"];
        nix.flake.autoArchive = true;
      };
      nixd.settings.diagnostic.suppress = ["sema-extra-with"];
    };
  };
  settingsJson = let
    merged = lib.recursiveUpdate (lib.recursiveUpdate baseSettings nixSettings) (lib.optionalAttrs nixToolsEnabled nixToolingSettings);
    withOverrides = lib.recursiveUpdate merged cfg.extraSettings;
    # Plain `//` (not recursiveUpdate) so removed keys really disappear.
    autoInstallExtensions =
      lib.filterAttrs (name: _: !builtins.elem name blacklistedExtensions)
      (withOverrides.auto_install_extensions or {});
  in
    withOverrides // {auto_install_extensions = autoInstallExtensions;};
  # The rest of dotfiles/zed (keymap, themes, prompts) is copied verbatim.
  zedConfigDir = pkgs.runCommandLocal "zed-config" {} ''
    set -euo pipefail
    mkdir -p $out
    cp -R ${../dotfiles/zed}/. $out/
    chmod -R u+w $out
    rm -f $out/settings.json
    cp ${pkgs.writeText "zed-settings.json" (builtins.toJSON settingsJson)} $out/settings.json
  '';
in {
  options.i4.zed = {
    enable = lib.mkEnableOption "Zed editor configuration";
    autoInstallExtensions = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      internal = true;
      readOnly = true;
      default = lib.attrNames (lib.filterAttrs (_: enabled: enabled == true) settingsJson.auto_install_extensions);
      description = "Effective extension allowlist for the deployment inventory.";
    };
    extraSettings = lib.mkOption {
      type = (pkgs.formats.json {}).type;
      default = {};
      description = "Host-specific settings to merge into Zed's settings.json.";
    };
  };

  config = lib.mkIf cfg.enable {
    # Zed discovers language servers and external formatters through the
    # login shell's PATH (`delegate.which` / `shell_env`), not through the
    # PATH prepended by the `programs.zed-editor.extraPackages` wrapper, which
    # Zed discards when it re-derives its environment. Install them into the
    # Home Manager profile instead, on every platform, so Zed uses the Nix
    # builds instead of downloading its own copies.
    home.packages = languageServers ++ formatters;

    programs.zed-editor.enable = !isDarwin;

    home.file.".config/zed".source = zedConfigDir;
  };
}
