{pkgs, ...}: let
  # Accept the license for this SDK without changing the host's package set.
  androidenv = pkgs.androidenv.override {licenseAccepted = true;};
  android = androidenv.composeAndroidPackages {
    platformVersions = ["30"];

    includeEmulator = true;
    includeSystemImages = true;

    systemImageTypes = ["google_apis"];
    abiVersions = ["x86_64"];

    includeNDK = false;
    includeCmake = false;
    includeSources = false;
  };

  sdk = "${android.androidsdk}/libexec/android-sdk";
in {
  hardware.graphics.enable = true;

  users.groups.adbusers = {};
  users.users.ilma4.extraGroups = ["kvm" "adbusers"];

  environment.systemPackages = [
    android.androidsdk # Also provides adb via Android platform-tools.
    android.emulator
    pkgs.jdk17
  ];

  environment.variables = {
    ANDROID_HOME = sdk;
    ANDROID_SDK_ROOT = sdk;
  };

  environment.sessionVariables.PATH = [
    "${sdk}/${android.cmdline-tools-package.path}/bin"
    "${sdk}/emulator"
  ];
}
