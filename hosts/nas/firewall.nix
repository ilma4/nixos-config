{
  config,
  constants,
  lib,
  ...
}: let
  cfg = config.i4.nasFirewall;
  fw = config.networking.firewall;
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

  config.assertions = [
    {
      assertion = fw.enable && fw.backend == "nftables" && fw.trustedInterfaces == ["lo"];
      message = "NAS ingress requires nftables and only loopback may bypass host filtering.";
    }
    {
      assertion =
        fw.allowedTCPPorts
        == []
        && fw.allowedTCPPortRanges == []
        && fw.allowedUDPPortRanges == []
        && lib.all (port: port == config.services.tailscale.port) fw.allowedUDPPorts;
      message = "Use i4.nasFirewall or interface rules, not global NAS ports (except Tailscale transport).";
    }
  ];

  # Rootful Podman DNAT runs before INPUT. Guard the translated endpoint in
  # FORWARD without changing outbound NAT for containers or the torrent VM.
  config.networking.nftables.tables.nas-ingress = {
    family = "inet";
    content = ''
      chain forward {
        type filter hook forward priority -10; policy accept;
        ct direction reply return
        ip daddr ${constants.nas.traefik-ip} tcp dport { 80, 443 } jump web
        iifname "tailscale0" ip daddr ${constants.nas.pihole.lan-ip} meta l4proto { tcp, udp } th dport 53 accept
        iifname "tailscale0" drop
      }
      chain web {
        iifname "enp2s0" ip saddr ${constants.nas.lan-subnet} ct status dnat accept
        iifname "tailscale0" ct status dnat accept
        drop
      }
    '';
  };

  config.networking.firewall.extraInputRules =
    lanRules "tcp" cfg.lanTCP
    + lanRules "udp" cfg.lanUDP
    + lib.optionalString (cfg.proxyTCP != []) ''
      iifname "podman*" ip saddr ${constants.nas.traefik-ip} ip daddr ${constants.nas.reverse-proxy-gateway} tcp dport ${ports cfg.proxyTCP} accept
    '';
}
