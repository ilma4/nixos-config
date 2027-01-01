{
  lib,
  pkgs,
  ...
}: {
  virtualisation.waydroid = {
    enable = true;
    # Waydroid prefers iptables-legacy, which this host's kernel does not provide.
    # Use nftables for Waydroid without changing the host firewall backend.
    package = pkgs.waydroid-nftables;
  };
  # Keep the container service available without starting it at boot.
  systemd.services.waydroid-container.wantedBy = lib.mkForce [];

  # Override the Waydroid module's unconditional trust of the Android bridge.
  networking.firewall.trustedInterfaces = lib.mkForce ["lo"];

  networking.firewall.extraCommands = ''
    # Insert in reverse order, ahead of even globally open ports. Allow replies
    # to host connections (ADB), DHCP and DNS. Leave forwarding/NAT to Waydroid.
    ip46tables -I nixos-fw -i waydroid0 -j DROP
    iptables -w -I nixos-fw -i waydroid0 -p udp --dport 67 -j ACCEPT
    iptables -w -I nixos-fw -i waydroid0 -p udp --dport 53 -j ACCEPT
    iptables -w -I nixos-fw -i waydroid0 -p tcp --dport 53 -j ACCEPT
    ip46tables -I nixos-fw -i waydroid0 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  '';
}
