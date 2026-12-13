from contextlib import nullcontext, suppress
import os
import platform
import shlex
import signal
import socket
import subprocess
import sys
import time

from deploy_mux import TAILSCALE_AUTH

import deploy_config as cfg
import deploy_core as core
import deploy_repo as repo


UPDATE = "sudo -n /run/current-system/sw/bin/update-to-latest.sh"
REVISION = "/run/current-system/sw/bin/i4-revision"
QUICKSILVER_SSH = ("tailscale", "ssh", "malakhov@quicksilver", "-o", "BatchMode=yes")


def nas_probe(command):
    errors = []
    for host in ("nas.local", "nas"):
        ssh = (*core.PROBE_SSH, f"ilma4@{host}")
        try:
            return ssh, core.probe(*ssh, command).stdout.strip()
        except core.TargetUnavailable as error:
            errors.append(f"{host}: {error}")
    raise core.TargetUnavailable("NAS SSH failed: " + "; ".join(errors))


def deploy_host(name, revision):
    with (repo.flake_ref(revision) if name == cfg.LOCAL else nullcontext()) as flake:
        return switch_host(name, revision, flake)


def switch_host(name, revision, flake):
    if name == cfg.LOCAL:
        # The standalone nix-rebuild wrapper snapshots files and drops Git metadata.
        rebuild, flake_output = ("darwin-rebuild", "quicksilver") if platform.system() == "Darwin" else (
            "nixos-rebuild", socket.gethostname()
        )
        command = ("sudo", rebuild, "switch", "--no-update-lock-file",
                   "--flake", f"{flake}#{flake_output}")
    else:
        if name == "quicksilver":
            ssh = QUICKSILVER_SSH
        else:
            ssh, _ = nas_probe("true")
        command = (*ssh, UPDATE)

    for attempt in range(1, 4):
        repo.check_revision(revision)
        print(f"Deploying {name} (attempt {attempt}/3)", flush=True)
        try:
            core.run(*command)
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            print(f"{name} failed; retrying in 1 second.", file=sys.stderr)
            time.sleep(1)
        else:
            break
    actual = core.output(REVISION) if name == cfg.LOCAL else core.output(*ssh, REVISION)
    if not cfg.REV_RE.fullmatch(actual):
        raise core.DeployError(f"{name} switched but did not report a valid revision.")
    return actual


def current_generation():
    try:
        return os.readlink("/run/current-system")
    except OSError:
        return None


def quicksilver_probe(remote_command):
    command = (*QUICKSILVER_SSH, "-o", "ConnectTimeout=5", remote_command)
    interactive = sys.stdin.isatty()
    auth_help = "Tailscale SSH login required; run `tailscale ssh malakhov@quicksilver true` interactively and retry."
    # SSH writes its browser challenge to stderr and then waits. Keep stdout
    # for the revision, but relay the challenge while the connection is alive.
    with subprocess.Popen(command, cwd=core.ROOT, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as proc:
        deadline = time.monotonic() + 20
        relayed = 0
        auth = finished = False
        try:
            while True:
                try:
                    stdout, stderr = proc.communicate(timeout=0.2)
                    finished = True
                except subprocess.TimeoutExpired as error:
                    stderr = error.stderr or b""
                if interactive and len(stderr) > relayed:
                    print(stderr[relayed:].decode(errors="replace"), file=sys.stderr, end="", flush=True)
                    relayed = len(stderr)
                message = stderr.decode(errors="replace").strip()
                if finished and proc.returncode == 0:
                    return stdout.decode().strip()
                if not auth and TAILSCALE_AUTH.search(message):
                    if not interactive or finished:
                        raise core.TargetUnavailable(auth_help)
                    auth = True
                    deadline = time.monotonic() + 180
                if finished:
                    if auth:
                        raise core.TargetUnavailable(auth_help)
                    if core.ssh_unavailable(command, proc.returncode, message):
                        raise core.TargetUnavailable(message or "Quicksilver SSH connection failed")
                    raise core.DeployError(message or f"Quicksilver SSH exited with code {proc.returncode}")
                if time.monotonic() >= deadline:
                    if auth:
                        raise core.TargetUnavailable(auth_help)
                    raise core.DeployError("Quicksilver SSH check timed out after 20s")
        finally:
            if not finished:
                # The Tailscale wrapper may have started an SSH proxy too.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def revision_probe_command():
    # Older systems may not have i4-revision. Treat absence as an empty
    # revision, but still propagate failures when the reporter exists.
    path = shlex.quote(REVISION)
    return f"if [ -e {path} ]; then {path}; fi"


def quicksilver_revision():
    return quicksilver_probe(revision_probe_command())


def live_host(job, entry):
    if job.name == cfg.LOCAL:
        actual = core.probe("sh", "-c", revision_probe_command()).stdout.strip()
        if actual == "null":
            generation = current_generation()
            if entry and generation and entry.get("generation") == generation:
                actual = entry["inputs"].get("revision", "")
    elif job.name == "quicksilver":
        actual = quicksilver_revision()
    else:
        _, actual = nas_probe(revision_probe_command())
    if not cfg.REV_RE.fullmatch(actual):
        return "pending", "active system did not report a valid Git revision"
    return ("deployed" if actual == job.desired["revision"] else "pending", f"running {actual[:12]}")


def nas_uses_laptop():
    store = "ssh-ng://nix-builder@msi-modern.local?ssh-key=/run/secrets/nas-msi-modern-builder-ssh-key"
    try:
        core.probe(*core.PROBE_SSH, "ilma4@nas.local",
              shlex.join(("sudo", "-n", "nix", "store", "info", "--store", store)), timeout=10)
        return True
    except core.DeployError as error:
        print(f"NAS builder unavailable ({error}); not ordering the two builds.")
        return False
