import base64
import json
import lzma
import os
import shlex
import stat

import deploy_config as cfg
import deploy_core as core


def bc250_tree(tree):
    files = {}
    for path in sorted(tree.rglob("*")):
        mode = path.lstat().st_mode
        name = path.relative_to(tree).as_posix()
        if stat.S_ISLNK(mode):
            files[name] = {"link": os.readlink(path)}
        elif stat.S_ISREG(mode):
            files[name] = {"mode": 0o755 if mode & stat.S_IXUSR else 0o644,
                           "data": base64.b64encode(path.read_bytes()).decode("ascii")}
        elif not stat.S_ISDIR(mode):
            raise core.DeployError(f"Unsupported BC250 configuration file: {path}")
    if not files:
        raise core.DeployError(f"No BC250 configuration files in {tree}")
    return files


def bc250_bundle(shared=None):
    return core.cached(shared, ("bc250_bundle",), _build_bc250_bundle)


def _build_bc250_bundle():
    host = core.ROOT / "hosts" / "bc250"
    payloads = {scope: {"files": bc250_tree(host / scope)} for scope in ("system", "home")}
    profile = "Dell_U2725QE_DisplayP3_v2.icm"
    archive = core.ROOT / "hosts" / "msi-modern" / f"{profile}.xz"
    try:
        profile_data = lzma.decompress(archive.read_bytes())
    except lzma.LZMAError as error:
        raise core.DeployError(f"Could not decompress {archive}: {error}") from error
    payloads["home"]["files"][f".local/share/color/icc/{profile}"] = {
        "mode": 0o600, "data": base64.b64encode(profile_data).decode("ascii")
    }
    payloads["system"]["sources"] = {
        path.name: base64.b64encode(path.read_bytes()).decode("ascii")
        for path in (host / "sources/hibernate/keep.rs", host / "sources/codex/transaction.rs")
    }
    # Only send tracked build inputs, never local makepkg output or benchmark patches.
    payloads["system"]["packages"] = {
        name: {file: base64.b64encode((host / "sources" / folder / file).read_bytes()).decode("ascii")
               for file in ("PKGBUILD", *patches)}
        for name, folder, *patches in (
            ("wlroots0.20-shared-blend", "wlroots-shared-blend",
             "wlroots-shared-blend.patch", "wlroots-readback-cache.patch", "wlroots-swapchain-log.patch",
             "wlroots-fsr.patch", "wlroots-fsr-direct.patch"),
            ("gamescope-dmabuf-extent", "gamescope-dmabuf-extent", "wayland-dmabuf-extent.patch"),
            ("winewayland-solid-window", "winewayland-solid-window", "solid-window.patch"),
        )
    }
    return (host / "receive.py").read_text(), {
        scope: json.dumps(payload, sort_keys=True, separators=(",", ":"))
        for scope, payload in payloads.items()
    }


def bc250_request(action, scope, receiver, payload):
    # Dropbear limits the SSH command string. Send the receiver as one JSON
    # line so it can still read the rest of stdin as the deployment payload.
    bootstrap = ('import json, sys; '
                 'exec(compile(json.loads(sys.stdin.readline()), "bc250/receive.py", "exec"), '
                 '{"__name__": "__main__"})')
    python = ("/usr/bin/python", "-I", "-c", bootstrap, action, scope)
    command = shlex.join(("sudo", "-n", *python) if scope == "system" else python)
    # Allow for toolchain downloads, dependency review and both native builds.
    timeout = (3600 if scope == "system" else 180) if action == "apply" else 20
    result = core.probe(*core.PROBE_SSH, "--", cfg.BC250, command,
                        input=json.dumps(receiver) + "\n" + payload, timeout=timeout)
    return json.loads(result.stdout)


def deploy_bc250(receiver, payloads):
    total = 0
    installed = []
    for scope, payload in payloads.items():
        result = bc250_request("apply", scope, receiver, payload)
        total += result["updated"]
        installed.extend(result.get("installed", []))
        if result["backup"]:
            print(f"{cfg.BC250}: {scope} backup: {result['backup']}", flush=True)
    detail = f"{cfg.BC250}: {total} file(s) updated"
    return detail + (f"; installed: {', '.join(installed)}" if installed else "")


def live_bc250(shared=None):
    receiver, payloads = bc250_bundle(shared=shared)
    checks = [bc250_request("check", scope, receiver, payload) for scope, payload in payloads.items()]
    drift = [path for check in checks for path in check["drift"]]
    inactive = [unit for check in checks for unit in check.get("inactive", [])]
    pending = []
    if packages := checks[0].get("packages"):
        pending.append("packages: " + ", ".join(packages))
    if drift:
        preview = ", ".join(drift[:4])
        more = f", and {len(drift) - 4} more" if len(drift) > 4 else ""
        pending.append(f"{len(drift)} file(s) differ: {preview}{more}")
    if inactive:
        pending.append("inactive: " + ", ".join(inactive))
    if pending:
        return "pending", "; ".join(pending)
    return "deployed", "managed files match"
