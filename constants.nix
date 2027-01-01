let
  nasTailscaleHost = "nas.tail09544e.ts.net";
  nasLanIp = "192.168.1.33";
  keenetic = {
    host = "192.168.1.1";
    lan-mac = "50:ff:20:ac:eb:2b";
    port = 2222;
    user = "admin";
    host-public-key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKAqkPTmmqOY1VsbmaM0cT0a+01sR+3UQpa/skoXXHdc";
    home-assistant-public-key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBK8TpOQBwiVzm9Vg5onk805awGo5ndBagWH55jYthkC69eogZ/uBMmK26qROK+lv0AyFZPWNRwqBMv1dcb9uRwxvq+EooNloA4h35CnQ//QEbSgKekfHB7keW17hceU5TA== home-assistant-to-keenetic";
    home-assistant-commands = [
      "show version"
      "show ip hotspot"
      "show interface"
      "show ip arp"
      "show associations"
      "show interface WifiMaster[01]/AccessPoint[0-9]"
    ];
  };
  # Quote spaces, but leave the Wi-Fi interface pattern as a shell glob.
  keeneticPatterns = builtins.concatStringsSep "|" (map (builtins.replaceStrings [" "] ["' '"]) keenetic.home-assistant-commands);
  keeneticCommand = ''case "$SSH_ORIGINAL_COMMAND" in ${keeneticPatterns}) exec /bin/ndmc -c "$SSH_ORIGINAL_COMMAND";; *) exit 126;; esac'';
  hetznerResticRepo = "/home/restic";
  nasServerHetznerResticRepo = "/home/nas-server";
  nasToHetznerStoragePublicKey = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBBBk731wlmUCTiba/tsS6H4cKrxG9vLCEYEwvryUVjlB8nwdj6yM2Ts/AqFq4fReScxilXCxEucORhPF2XxjOxXN3Dp3B9Ox2ukNl7hR1dFgAAqmD8GRWSyO3oArKhvCXg== nas-to-hetzer-storage-backup";
  # Public key for the NAS /srv (nas-server) Hetzner backup key, ECDSA P-384.
  nasToHetznerStorageNasServerPublicKey = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBGOfu1Tk0iqwAPNisRK3lm5U2yY7S5ePN+GHKBB5FJjaEglwswU2d04lS5N6OQf72iE5ShLDEC4xUsKi7/ex9hlpv451XIcG11OoKfuJPPn+gQsVx/ZNMpRz4YeZc/jNOw== nas-to-hetzer-storage-nas-server";

  # msi-modern TPM2 P-384 GitHub authentication and signing key
  msiModernGithubP384Key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBKUmqLLrQQ0L5PLVXheC/1zX+1L9EwrJg0vp9Bt75QQCl1gctaQEt0GpmcqxrhxPE2PqUF7B8aB7YA5kx0RX+Mn/cHhTZ7CVw5qLpUUPaLKWTbfeze/7o8Ayz/ltyYogyQ== ilma4@msi-modern | GitHub SSH authentication and signing | TPM 2.0 ECDSA P-384";
in {
  inherit keenetic;
  # For new main and GitHub keys, include the machine, purpose, and where the
  # private key is stored in the SSH key comment (e.g. "msi-modern GitHub TPM2").
  # How to add a new key: docs/new-main-ssh-key.md
  main-pub-keys = [
    # Bitwarden 'main-key'
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFdYWQA91YiviGcsXEVUf4/dbAU2So1AAa1qU6ZFlx7A"

    # msi-modern TPM2 P-384 main key (non-exportable private key)
    "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBKjzZVy7d9jozCHnzGjIcLazhwbPGfoEEIP9b6HDS0WPvJsZgU6BgxaxUel99J/Ey4Wm2ZZz+fDFVPAQVgD+6wK/QZFB+9WA9UY3iOok32Tstk/u0GQ+0dNJD3lEuf2pdA== ilma4@msi-modern | Main SSH authentication | TPM 2.0 ECDSA P-384"
  ];
  github-pub-keys = [
    # Bitwarden ssh key
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM/LF/1Qn7CPiHRcfdo532DOb22vG66YGhYHF9x1Fph7"

    msiModernGithubP384Key
  ];
  msi-modern-github-p384-pub-key = msiModernGithubP384Key;
  msi-modern-builder-user = "nix-builder";
  msi-modern-host-public-key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBBdK60+9LCxUSoxeQqkp2Etvy/WzdeJOB6eLGI/i7gyDfc+fpa19oVXhKPKYZVQpUjkFI9VQbVuFirnJBpKu0fs+l8r+ZPUTI8TWCwUnnMGvi++/loSaXF1ikxNrsgXGEg==";

  gsettings-desktop-schema-data-dir = package: "${package}/share/gsettings-schemas/${package.name}";

  telegram = {
    my-id-secret = "telegram/my_id";
    mallard = {
      api-key-secret = "telegram/mallard/api_key";
    };
  };

  ntfy = rec {
    host = "ntfy.ilma4.home.arpa";
    port = 2586;
    base-url = "https://${host}";
    local-base-url = "http://127.0.0.1:${toString port}";
    topic = "notifications";
  };

  mail-archive = {
    uid = 807;
    gid = 807;
    home = "/var/lib/mail-archive";
    mailRoot = "/srv/mail";
    index = "/var/lib/mail-index";
    configDir = "/etc/mail-archive";
    secretDir = "/run/secrets";
    accounts = ["gmail" "yandex" "proton"];
    cypht = {
      host = "cypht.ilma4.home.arpa";
      port = 8088;
      proxyGateway = "10.20.0.1";
      data = "/srv/cypht";
    };
  };

  # NAS /srv backup on the Hetzner Storage Box: a separate repository from
  # hetzer-restic, served append-only to its own key only.
  nas-server-hetzner = rec {
    repo = nasServerHetznerResticRepo;
    password-secret = "restic_password/nas_server_hetzner";
    password-file = "/run/secrets/${password-secret}";
    old-password-secret = null;
    old-password-file =
      if old-password-secret == null
      then null
      else "/run/secrets/${old-password-secret}";
  };

  hetzer-restic = rec {
    repo = hetznerResticRepo;
    password-secret = "restic_password/hetzer_storage_box";
    password-file = "/run/secrets/${password-secret}";
    old-password-secret = null;
    old-password-file =
      if old-password-secret == null
      then null
      else "/run/secrets/${old-password-secret}";
  };

  quicksilver = {
    hostname = "DE-UNIT-1832";
    tailscale-host = "quicksilver.tail09544e.ts.net";
    # Quicksilver and msi-modern share the append-only NAS staging repository.
    backup-password-secret = "restic_password/quicksilver_local";
    backup-private-secret = "quicksilver-backup-key";
    backup-pub-key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBAtVlvE4Yx/cPONdq6QxnHuwV2NddXAo8tBNRO/RicA+Aw8Cz1OQMWFQgYRJ/iuc2JfTr9JHtZNfnXUVskSYMG/E944TylocuQx+CaoWRGVbXTEGbzWaMl/JtFrRHt7aFQ== quicksilver-backup-key";
  };

  backup-ssh-keys = {
    nas-to-hetzer-storage = {
      private-secret = "backup_ssh/nas_to_hetzer_storage/private_key";
      public-secret = "backup_ssh/nas_to_hetzer_storage/public_key";
      public-key = nasToHetznerStoragePublicKey;
    };
    nas-to-hetzer-storage-nas-server = {
      private-secret = "backup_ssh/nas_to_hetzer_storage_nas_server/private_key";
      public-secret = "backup_ssh/nas_to_hetzer_storage_nas_server/public_key";
      public-key = nasToHetznerStorageNasServerPublicKey;
    };
  };

  # Install and preserve restricted authorized_keys entries on their designated target.
  protected-ssh-keys.keenetic-keys = [
    ''from="${nasLanIp}",restrict,command="${builtins.replaceStrings ["\""] ["\\\""] keeneticCommand}" ${keenetic.home-assistant-public-key}''
  ];
  protected-ssh-keys.hetzner-keys =
    [
      ''restrict,command="rclone serve restic --stdio --append-only ${hetznerResticRepo}" ${nasToHetznerStoragePublicKey}''
    ]
    ++ (
      if nasToHetznerStorageNasServerPublicKey == ""
      then []
      else [
        ''restrict,command="rclone serve restic --stdio --append-only ${nasServerHetznerResticRepo}" ${nasToHetznerStorageNasServerPublicKey}''
      ]
    );

  bc250 = {
    lan-ip = "192.168.1.101";
    recovery-ssh = {
      alias = "bc250-recovery";
      partition-uuid = "f7feeb78-9e57-4361-b03a-ae9d4a8bb19b";
      mount-point = "/var/lib/bc250-recovery-ssh";
      host-public-key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBKyk5XP1JCtyuU2mZlotVCBqBVQZXYodipSw4ZytHu4v3q2GP2CHYiNII7cNGL4qAH8tL6e27oj8G67HpRZzIzxH1UWIQAiuaBxQiPfP+KyVa9El+CfL/mmvjBB5XGbudw==";
    };
  };

  nas = {
    lan-ip = nasLanIp;
    lan-subnet = "192.168.1.0/24";
    lan-ipv6-subnet = "fdf4:ae3b:c1be::/64";
    hdds = {
      seagate = "/dev/disk/by-id/ata-ST4000DM004-2U9104_ZW62WG3D";
      wd = "/dev/disk/by-id/ata-WDC_WD40EFPX-68C6CN0_WD-WX42D44C18S3";
    };
    host-public-key = "ecdsa-sha2-nistp384 AAAAE2VjZHNhLXNoYTItbmlzdHAzODQAAAAIbmlzdHAzODQAAABhBL4B1QTJ2fuEMR0IEjrBnwnVfXYME0O7ldiyAz+XdFVgRl+Llg/X0skKND75ndDT76HSWD+AS6Lu1YQor0Nv3t9ohjwiFpw+w5gagwRIHw/KWYrQboVmcYExHVKp8NpH2g==";
    pihole = {
      lan-ip = "192.168.1.200";
      host-subnet = "10.78.0.0/30";
      host-gateway = "10.78.0.1";
      host-ip = "10.78.0.2";
    };

    reverse-proxy-gateway = "10.20.0.1";
    traefik-ip = "10.20.0.2";
    traefik-certs-dir = "/var/lib/nginx-reverse-proxy/certs";
    matrix-host = "matrix.ilma4.home.arpa";
    tailscale-host = nasTailscaleHost;
    tailscale-ip = "100.83.71.113";
    matrix-tailscale-port = 8443;
    immich-tailscale-port = 9443;
    rsshub = {
      host = "rsshub.ilma4.home.arpa";
      port = 1200;
    };
    obsidian-livesync = {
      host = nasTailscaleHost;
      ip = "10.20.0.3";
      port = 5984;
    };

    # for personal backups
    restic-ilma4 = rec {
      location = "/mnt/hdd/restic";
      password-secret = "restic_password/ilma4_legacy";
      password-file = "/run/secrets/${password-secret}";
      old-password-secret = null; # used to migrate passwod on repo
      old-password-file =
        if old-password-secret == null
        then null
        else "/run/secrets/${old-password-secret}";
    };
    # for servers data backup: snapshots are created on the SSD staging
    # repo and copied to the HDD repo, both using this password.
    restic-server = rec {
      local-location = "/mnt/ssd/restic-server";
      hdd-location = "/mnt/hdd/restic-server";
      password-secret = "restic/server";
      password-file = "/run/secrets/${password-secret}";
      old-password-secret = null; # used to migrate password on repo
      old-password-file =
        if old-password-secret == null
        then null
        else "/run/secrets/${old-password-secret}";
    };
  };
}
