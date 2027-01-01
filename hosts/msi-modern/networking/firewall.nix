{
  config,
  constants,
  lib,
  ...
}: let
  subnet = constants.nas.lan-subnet;
  sshPorts = config.services.openssh.ports;
  llamaPort = toString config.services.llama-cpp.settings.port;
in {
  services.openssh.openFirewall = false;
  networking.firewall.interfaces.${config.services.tailscale.interfaceName}.allowedTCPPorts = let
    inherit (config.services.prometheus.exporters) node smartctl;
  in
    sshPorts
    ++ lib.optional node.enable node.port
    ++ lib.optional smartctl.enable smartctl.port;

  # home-lan.nix creates the verified interface chain before these rules run.
  networking.firewall.extraCommands = lib.mkAfter ''
    ${lib.concatMapStringsSep "\n" (port: ''
        iptables -w -A nixos-fw -s ${subnet} -p tcp --dport ${toString port} -j i4-home-lan
      '')
      sshPorts}
    iptables -w -A nixos-fw -s ${subnet} -p tcp --dport ${llamaPort} -j i4-home-lan
    # AusweisApp smartphone card reader discovery.
    iptables -w -A nixos-fw -s ${subnet} -p udp --dport 24727 -j i4-home-lan
  '';
}
