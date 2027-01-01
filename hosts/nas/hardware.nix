{...}: {
  imports = [./hardware-configuration.nix];

  # TPM2 is enrolled separately with systemd-cryptenroll, bound to PCR 7.
  # Keep the existing LUKS passphrase slot for console/initrd SSH fallback.
  boot.initrd.systemd.tpm2.enable = true;
  boot.initrd.luks.devices.root.crypttabExtraOpts = ["tpm2-device=auto"];

  # Use the systemd-boot EFI boot loader.
  boot.loader = {
    efi = {
      canTouchEfiVariables = true;
    };
    systemd-boot = {
      enable = true;
    };
  };

  hardware.bluetooth.enable = true; # enables support for Bluetooth

  # ASUS USB-BT500 (RTL8761BU, 0b05:190e): the only USB device on the bus
  # allowed to runtime-suspend, and it reset-storms on scan-disable timeouts
  # (command 0x2042 tx timeout). Keep it powered; the Zigbee dongles on the
  # same bus already run with power/control=on and are stable.
  services.udev.extraRules = ''
    SUBSYSTEM=="usb", ATTRS{idVendor}=="0b05", ATTRS{idProduct}=="190e", TEST=="power/control", ATTR{power/control}="on", ATTR{power/autosuspend_delay_ms}="-1"
  '';
  boot.extraModprobeConfig = ''
    options btusb enable_autosuspend=0
  '';
}
