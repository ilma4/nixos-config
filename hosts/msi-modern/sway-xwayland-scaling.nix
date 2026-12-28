{
  # Keep the locked Sway and wlroots releases. Patch only the wlroots
  # instance used by Sway, and share patched Sway with Home Manager.
  nixpkgs.overlays = [
    (_final: prev: let
      fetchSwayPatch = rev: hash:
        prev.fetchurl {
          url = "https://github.com/kinyoklion/sway/commit/${rev}.patch";
          inherit hash;
        };
      wlroots = prev.wlroots_0_20.overrideAttrs (old: {
        patches = (old.patches or []) ++ [
          (prev.fetchurl {
            # Use the wlroots 0.20 backport from the SwayFX fork.
            url = "https://raw.githubusercontent.com/kinyoklion/swayfx/32c9f236b50dfa8311f0c9567fca5a70f784edf0/contrib/x11-scaling/wlroots/0001-Add-server-side-per-client-scale-override-for-Xwayla.patch";
            hash = "sha256-5i8lRnZufeW6agclroaZkS+NCDFhZJv/sgTzvYTcl2Y=";
          })
        ];
      });
    in {
      sway-unwrapped = (prev.sway-unwrapped.override {wlroots_0_20 = wlroots;}).overrideAttrs (old: {
        patches = old.patches ++ [
          # XWayland self-scaling and the follow-up for input and clipping.
          (fetchSwayPatch "78f195b53716e4e5e37f3aaa81cd315904aed95e" "sha256-fcMDrkFj0SuRCCMz0kX6MNYI3H8udF75snDwt/58Gak=")
          (fetchSwayPatch "781a1e79798bb15e3c2e42c84d9c80de620711ec" "sha256-YgvV9JgxOPYIVUbfhTdYF7xgcHEEF7/qvPm8JjkuoC4=")
        ];
      });
    })
  ];
}
