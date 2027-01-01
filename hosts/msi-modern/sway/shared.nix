{
  config,
  lib,
  pkgs,
  ...
}: rec {
  swaymsg = "${pkgs.sway}/bin/swaymsg";
  dell = "Dell Inc. DELL U2725QE 7WH9B34";
  grim = "${pkgs.grim}/bin/grim";
  wl-copy = "${pkgs.wl-clipboard}/bin/wl-copy";
  slurp = "${pkgs.slurp}/bin/slurp";
  termWithName = "${foot} --app-id";
  tofi = "${pkgs.tofi}/bin/tofi";
  tofi-flags = "--width 800 --height 700  --font ${pkgs.jetbrains-mono}/share/fonts/TTF/JetBrainsMono-Light.ttf";
  foot = lib.getExe config.programs.foot.package;
  bluetoothManager = "${termWithName} bluetui --title=Bluetooth ${lib.getExe pkgs.bluetui}";
  systemctl = "${lib.getExe' pkgs.systemd "systemctl"} --user";
  sleepInhibitor = mode: "waybar-keep-awake@${mode}.service";
  displayInhibitor = sleepInhibitor "display";
  systemInhibitor = sleepInhibitor "system";
  displayInhibited = "${systemctl} is-active --quiet ${displayInhibitor}";
  sleepInhibited = "${displayInhibited} ${systemInhibitor}";
}
