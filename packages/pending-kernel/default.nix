{pkgs, lib}: let
  pending-kernel = pkgs.writers.writePython3Bin "pending-kernel" {
    doCheck = false; # disable PEP style checks
  } (builtins.readFile ./pending-kernel.py);
in
  pending-kernel.overrideAttrs (old: {
    meta =
      old.meta
      // {
        description = "Detect whether a NixOS reboot would switch kernels";
        mainProgram = "pending-kernel";
        license = lib.licenses.mit;
      };
  })
