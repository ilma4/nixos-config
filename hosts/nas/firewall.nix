{
  config,
  constants,
  lib,
  ...
}: let
  cfg = config.i4.nasFirewall;
  portList = description:
    lib.mkOption {
      type = lib.types.listOf lib.types.port;
      default = [];
      inherit description;
    };
  ports = xs: "{ ${lib.concatMapStringsSep ", " toString (lib.unique xs)} }";
  lanRules = protocol: xs:
    lib.optionalString (xs != []) ''
      iifname "enp2s0" ip saddr ${constants.nas.lan-subnet} ${protocol} dport ${ports xs} accept
      iifname "enp2s0" ip6 saddr ${constants.nas.lan-ipv6-subnet} ${protocol} dport ${ports xs} accept
    '';
in {
  options.i4.nasFirewall = {
    lanTCP = portList "Host TCP ports for clients on the physical home LAN.";
    lanUDP = portList "Host UDP ports for clients on the physical home LAN.";
    proxyTCP = portList "Host backends reached by Traefik on the reverse proxy gateway.";
  };
  config.networking.firewall.extraInputRules =
    lanRules "tcp" cfg.lanTCP
    + lanRules "udp" cfg.lanUDP
    + lib.optionalString (cfg.proxyTCP != []) ''
      iifname "podman*" ip saddr ${constants.nas.traefik-ip} ip daddr ${constants.nas.reverse-proxy-gateway} tcp dport ${ports cfg.proxyTCP} accept
    '';
}
