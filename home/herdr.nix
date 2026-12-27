{
  config,
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: let
  cfg = config.i4.herdr;
in {
  options.i4.herdr.enable = lib.mkEnableOption "herdr terminal workspace manager";

  config = lib.mkIf cfg.enable {
    programs.herdr = {
      enable = true;
      # On Darwin, the unstable build pulls in an uncached Zig bootstrap
      # that fails to compile. Use the cached Darwin package instead.
      package = if pkgs.stdenv.hostPlatform.isDarwin then pkgs.herdr else pkgs-unstable.herdr;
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
