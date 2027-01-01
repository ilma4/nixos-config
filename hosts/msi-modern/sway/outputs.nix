{
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (import ./shared.nix {inherit config lib pkgs;}) dell;
  # From Dell's U2725QE driver: https://www.catalog.update.microsoft.com/Search.aspx?q=U2725QE
  dellDisplayP3Profile = pkgs.runCommand "Dell_U2725QE_DisplayP3_v2.icm" {nativeBuildInputs = [pkgs.xz];} ''
    set -euo pipefail
    xz -dc ${../Dell_U2725QE_DisplayP3_v2.icm.xz} > "$out"
  '';
in {
  # The Dell can report both HDMI and DisplayPort at once. Kanshi needs a
  # profile that accounts for every connected output, even disabled ones.
  services.kanshi = {
    enable = true;
    settings =
      map (dock: {
        profile = {
          name = dock.name;
          outputs =
            [
              {
                criteria = dock.criteria;
                status = "enable";
                mode = "3840x2160@120Hz";
                scale = 2.0;
                # VRR caused rapid brightness flicker on the Dell U2725QE at 4K/120 Hz.
                adaptiveSync = false;
                position = "0,0";
              }
              {
                criteria = "eDP-1";
                status = "disable";
              }
            ]
            ++ dock.extraOutputs;
        };
      }) [
        {
          name = "dell-u2725qe-dual-input";
          criteria = "DP-1";
          extraOutputs = [
            {
              criteria = dell;
              status = "disable";
            }
          ];
        }
        {
          name = "dell-u2725qe";
          criteria = "DP-1";
          extraOutputs = [];
        }
      ]
      ++ [
        {
          profile = {
            name = "internal-with-dell-hdmi";
            outputs = [
              {
                criteria = "eDP-1";
                status = "enable";
                scale = 1.0;
                position = "0,0";
              }
              {
                criteria = dell;
                status = "disable";
              }
            ];
          };
        }
        {
          profile = {
            name = "internal";
            outputs = [
              {
                criteria = "eDP-1";
                status = "enable";
                mode = "1920x1080@60Hz";
                scale = 1.0;
                position = "0,0";
              }
            ];
          };
        }
      ];
  };

  wayland.windowManager.sway.config.output = {
    eDP-1 = {
      scale = "1.0";
      adaptive_sync = "on";
      position = "0 0";
    };
    ${dell} = {
      color_profile = "icc ${dellDisplayP3Profile}";
      hdr = "off";
      render_bit_depth = "10";
    };
  };
}
