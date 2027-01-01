{lib, ...}: {
  imports = [
    ./firewall.nix
    ./home-lan.nix
    ./waydroid.nix
  ];

  networking.hostName = "msi-modern";

  i4.avahi.enable = true;
  # Advertise msi-modern.local without relaying mDNS between Wi-Fi and Ethernet.
  services.avahi.settings.reflector.enable-reflector = lib.mkForce false;

  # Reach the NAS HTTPS proxy and Pi-hole via the NAS's advertised /23 when away.
  services.tailscale = {
    useRoutingFeatures = "client";
    extraSetFlags = ["--accept-routes=true"];
  };

  i4.initrd-ssh.enable = true;
  # DHCP for ethernet to usb adapters
  boot.initrd.systemd.network.networks."10-lan" = {
    matchConfig.Name = "en*";
    # "ipv4" to start dhcp client only on ipv4 and speed up the boot
    # "yes" will start two dhcp clients (both on ipv4 and ipv6) which works
    # but may be slower
    networkConfig.DHCP = "ipv4";
  };

  # Configure network connections interactively with nmcli or nmtui.
  # Let route metrics prefer Ethernet without disconnecting Wi-Fi. Reconnecting
  # Wi-Fi on link loss can fail when its keyring-owned password is unavailable.
  networking.networkmanager.enable = true;
  networking.networkmanager.settings.connectivity = {
    enabled = true;
    # Plain HTTP allows captive portals to intercept the probe.
    uri = "http://nmcheck.gnome.org/check_network_status.txt";
    response = "NetworkManager is online";
  };
  users.users.ilma4.extraGroups = ["networkmanager"];

  # When Wi-Fi and Ethernet share a LAN, don't let either interface answer ARP
  # for the other's address or use the other's address in its own ARP requests.
  boot.kernel.sysctl = {
    "net.ipv4.conf.all.arp_ignore" = 1;
    "net.ipv4.conf.all.arp_announce" = 2;
  };
}
