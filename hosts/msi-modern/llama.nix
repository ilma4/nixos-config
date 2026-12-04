{
  lib,
  pkgs,
  pkgs-unstable,
  ...
}: let
  port = 8080;
  modelName = "gemma-4-12B-it-qat-UD-Q4_K_XL";
  modelUrl = "https://huggingface.co/unsloth/gemma-4-12B-it-qat-GGUF/resolve/980b060c40a8539ac159e0501a3e0f66a6365af3";
  model = pkgs.fetchurl {
    name = "${modelName}.gguf";
    url = "${modelUrl}/${modelName}.gguf?download=true";
    hash = "sha256-kP1E4p4NfP/rD9ANxzz9q57QsOlTBuz3gh6mNMlAw3A=";
  };
  mmproj = pkgs.fetchurl {
    name = "mmproj-F16.gguf";
    url = "${modelUrl}/mmproj-F16.gguf?download=true";
    hash = "sha256-7MTpMSjag2O32/IZPquYzxFCNT9SzqoMlcCHKZeqrdM=";
  };
  modelsPresetFile = pkgs.writeText "llama-models.ini" (lib.generators.toINI {} {
    ${modelName} = {
      model = "${model}";
      mmproj = "${mmproj}";
      spec-type = "none";
      load-on-startup = false;
      sleep-idle-seconds = 300;
      temp = 1.0;
      top-p = 0.95;
      top-k = 64;
    };
  });
in {
  services.llama-cpp = {
    enable = true;
    # Use CPU while Vulkan submissions can trip the Intel i915 watchdog.
    # https://github.com/ggml-org/llama.cpp/issues/32370
    # https://github.com/ggml-org/llama.cpp/pull/32516
    # Once the fix ships in nixpkgs, switch back to llama-cpp-vulkan,
    # restore n-gpu-layers = 999 and the service's render/video groups,
    # and verify inference no longer triggers GPU fence timeouts.
    package = pkgs-unstable.llama-cpp;
    settings = {
      host = "0.0.0.0";
      inherit port;
      # Start the router without loading a model; load Gemma on the first request.
      models-preset = modelsPresetFile;
      no-ui = true;
      # Disable the RAM prompt cache and automatic reuse of live slot state.
      cache-ram = 0;
      no-cache-idle-slots = true;
      no-cache-prompt = true;
      ctx-checkpoints = 0;
      # Explicit /slots save and restore use the SSD-backed systemd CacheDirectory.
      slot-save-path = "/var/cache/llama-cpp";
    };
    openFirewall = false;
  };

  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s 192.168.1.0/24 --dport ${toString port} -j nixos-fw-accept
  '';
}
