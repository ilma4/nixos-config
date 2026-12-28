{
  config,
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: let
  cfg = config.i4.herdr;
  # On Darwin, the unstable build pulls in an uncached Zig bootstrap
  # that fails to compile. Use the stable nixpkgs package as the base instead.
  herdr =
    if pkgs.stdenv.hostPlatform.isDarwin
    then pkgs.herdr
    else pkgs-unstable.herdr;
  # Herdr 0.9.5 tells pane apps about a theme change before OSC 11 returns
  # the new background. Backport upstream #5517 for Foot and other terminals
  # that report theme changes live. Drop this when updating past 0.9.5.
  themeSyncPatch = pkgs.fetchurl {
    url = "https://github.com/herdrdev/herdr/commit/3f5032c963ee6a3e37eae7c8747b8196ef1dc1db.patch";
    hash = "sha256-aekJJxBzotTCRxi3xb3CFWDZjMJorjqBpaeIEKNYAbE=";
  };
in {
  options.i4.herdr.enable = lib.mkEnableOption "herdr terminal workspace manager";

  config = lib.mkIf cfg.enable {
    programs.herdr = {
      enable = true;
      package =
        if herdr.version == "0.9.5"
        then herdr.overrideAttrs (old: {patches = (old.patches or []) ++ [themeSyncPatch];})
        else herdr;
      settings = {
        # Preserved from the herdr-created ~/.config/herdr/config.toml
        # so Home Manager takes over that file without losing them.
        onboarding = false;
        theme = {
          # Follow the host terminal's light/dark appearance:
          # one-dark in dark mode, one-light in light mode.
          name = "one-dark";
          auto_switch = true;
          dark_name = "one-dark";
          light_name = "one-light";
        };
        keys = {
          # In navigate mode, shift+j/shift+k switch spaces just like
          # down/up do. Plain j/k keep their default pane navigation.
          navigate_workspace_up = ["up" "shift+k"];
          navigate_workspace_down = ["down" "shift+j"];
        };
        ui = {
          # Create new tabs immediately with generated (numbered) names
          # instead of prompting for a name first.
          prompt_new_tab_name = false;
        };
      };
    };
  };
}
