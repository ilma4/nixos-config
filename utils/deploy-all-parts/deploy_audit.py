import json
from pathlib import Path
import platform
import shlex
import sys

from deploy_mux import clean_line

import deploy_config as cfg
import deploy_core as core
import deploy_hosts as hosts
import deploy_repo as repo


def audit_targets(apps):
    local = local_output()
    return tuple(f"{cfg.LOCAL if config == local else config}-{app}" for app in apps for config in cfg.AUDIT_CONFIGS[app])


def local_output():
    return "quicksilver" if platform.system() == "Darwin" else cfg.LOCAL.removeprefix("local:").split(".")[0]


def is_audit(name):
    host, _, app = name.rpartition("-")
    return (local_output() if host == cfg.LOCAL else host) in cfg.AUDIT_CONFIGS.get(app, ())


AUDIT_SETTINGS = {"zed": """usr:
let zed = usr.programs.zed-editor or {}; in
if (usr.i4.zed.enable or false) || (zed.enable or false) then {
  home = usr.home.homeDirectory;
  dataHome = usr.xdg.dataHome;
  extensions = (if usr.i4.zed.enable or false then
    usr.i4.zed.autoInstallExtensions or (throw "This revision does not expose the Zed extension inventory settings")
    else [])
    ++ (if zed.enable or false then (zed.extensions or []) ++
      builtins.filter (id: zed.userSettings.auto_install_extensions.${id} == true)
        (builtins.attrNames (zed.userSettings.auto_install_extensions or {}))
    else []);
} else null
""", "pi": """usr:
if usr.i4.pi.enable or false then {
  home = usr.home.homeDirectory;
  packages = usr.i4.pi.packages or (throw "This revision does not expose the Pi package inventory settings");
  files = map (file: file.target)
    (builtins.filter (file: file.enable && builtins.match "[.]pi/agent/.*" file.target != null)
      (builtins.attrValues usr.home.file));
} else null
"""}


def evaluate_settings(config, user, revision, expression):
    outputs = "darwinConfigurations" if config == "quicksilver" else "nixosConfigurations"
    with repo.flake_ref(revision) as flake:
        result = core.probe("nix", "eval", "--no-update-lock-file", "--json",
                            f"{flake}&rev={revision}#{outputs}.{config}.config.home-manager.users.{user}",
                            "--apply", expression, timeout=60)
    return json.loads(result.stdout)


def batch_settings(config, user, revision):
    # Evaluate the Home Manager user once, forcing only the inventory fields.
    fields = "".join(f"{app} = ({expression}) usr;\n" for app, expression in AUDIT_SETTINGS.items())
    try:
        return evaluate_settings(config, user, revision, "usr: {\n" + fields + "}")
    except core.COMMAND_ERRORS:
        # Older revisions or a broken app must not hide another app's audit.
        # Share the failure too, so just one worker attempts the batch.
        return None


def audit_settings(config, user, app, revision, *, batch=False):
    if batch:
        settings = core.worker_input_snapshot(f"audit.{config}.{user}",
                                              lambda: batch_settings(config, user, revision))
        if settings is not None:
            return settings[app]
    return evaluate_settings(config, user, revision, AUDIT_SETTINGS[app])


def audit_probe(host, user, home, app, settings):
    script = (Path(__file__).resolve().parents[1] / "deploy_inventory.py").read_text()
    args = ("-c", script, app, json.dumps(settings))
    if host == cfg.LOCAL:
        if Path(home).resolve() != Path.home().resolve():
            raise core.TargetUnavailable(f"Run this audit as {user} (configured home: {home})")
        return core.probe(sys.executable, *args).stdout
    path = f"{home}/.nix-profile/bin:/etc/profiles/per-user/{user}/bin:/run/current-system/sw/bin:/usr/bin:/bin"
    remote = ("env", f"PATH={path}", "python3", *args)
    command = shlex.join(remote)
    if host == "quicksilver":
        return hosts.quicksilver_probe(command)
    try:
        return core.probe(*core.PROBE_SSH, "--", f"{user}@{host}.local", command).stdout
    except core.TargetUnavailable:
        return core.probe(*core.PROBE_SSH, "--", f"{user}@{host}", command).stdout


def live_audit(name, revision, *, batch=False):
    host, app = name.rsplit("-", 1)
    config = local_output() if host == cfg.LOCAL else host
    user = "malakhov" if config == "quicksilver" else "ilma4"
    settings = audit_settings(config, user, app, revision, batch=batch)
    if settings is None:
        return "reported", f"{app} is not enabled for {user}"
    root, items = json.loads(audit_probe(host, user, settings["home"], app, settings))
    count = sum(map(len, items.values()))
    lines = [f"{category}: {clean_line(item)}" for category, values in items.items() for item in values]
    detail = f"{count} unmanaged item(s) in {clean_line(root)}" if count else "No unmanaged items found"
    if lines:
        print("\n".join(lines), flush=True)
    return "reported", "\n".join([detail, *lines])
