{
  config,
  constants,
  lib,
  ...
}: let
  subnet = constants.nas.lan-subnet;
  sshPorts = config.services.openssh.ports;
  llama = config.services.llama-cpp;
in {
  services.openssh.openFirewall = false;
  networking.firewall.interfaces.${config.services.tailscale.interfaceName}.allowedTCPPorts = let
    inherit (config.services.prometheus.exporters) node smartctl;
  in
    sshPorts
    ++ lib.optional llama.enable llama.settings.port
    ++ lib.optional node.enable node.port
    ++ lib.optional smartctl.enable smartctl.port;

  # Allow SSH from this subnet on any network, not just at home.
  networking.firewall.extraCommands = lib.concatMapStrings (port: ''
    iptables -w -A nixos-fw -s ${subnet} -p tcp --dport ${toString port} -j nixos-fw-accept
  '') sshPorts;
}
