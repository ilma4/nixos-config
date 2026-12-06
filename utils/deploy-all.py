#!/usr/bin/env python3
"""Deploy hosts and optional infrastructure; track last successful deployments."""

import argparse
import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
KEY_JOBS = ("bazzite-keys", "keenetic-keys", "hetzner-keys")
EXTRAS = (*KEY_JOBS, "tailscale", "recovery")
LOCAL = "local:" + socket.gethostname()
HOSTS = (LOCAL, "nas", "quicksilver")
BAZZITE = "ilma4@bazzite"
KEENETIC = "admin@192.168.1.1"
RECOVERY_PARTITION = "/dev/nvme0n1p3"
HETZNER = "u478838@u478838.your-storagebox.de"
BUILDER = "msi-modern.local"
ISO_OUTPUT = "packages.x86_64-linux.troubleshooting-iso"
UPDATE = "sudo -n /run/current-system/sw/bin/update-to-latest.sh"
REVISION = "/run/current-system/sw/bin/i4-revision"
STRICT_SSH = ("ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8")
PROBE_SSH = (*STRICT_SSH, "-o", "BatchMode=yes")
REV_RE = re.compile(r"[0-9a-f]{40}")


class DeployError(Exception):
    pass


def run(*args, **kwargs):
    return subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def probe(*args, input=None, timeout=20, ok=(0,), detached=False):
    kwargs = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                                timeout=timeout, start_new_session=detached, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise DeployError(f"{args[0]} timed out after {timeout}s") from error
    if result.returncode not in ok:
        lines = result.stderr.strip().splitlines()
        message = next((line.strip() for line in lines if line.lstrip().lower().startswith("error:")),
                       lines[-1].strip() if lines else f"{args[0]} exited with code {result.returncode}")
        raise DeployError(message)
    return result


def jj(*args):
    return output("jj", *args)


def revision_at(revset):
    revision = jj("log", "--no-graph", "-r", revset, "-T", 'commit_id ++ "\\n"')
    if not REV_RE.fullmatch(revision):
        raise DeployError(f"Expected exactly one commit at {revset}.")
    return revision


def parent_revision():
    return revision_at("@-")


def clean_revision():
    if changes := jj("diff", "--summary", "--color", "never"):
        raise DeployError(f"Repository has uncommitted or untracked changes:\n{changes}")
    return parent_revision()


def check_revision(expected):
    if clean_revision() != expected:
        raise DeployError("The deployment revision changed during the run. Start again.")


def confirm(message, *, default=False):
    if not sys.stdin.isatty():
        return False
    try:
        reply = input(f"{message} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except EOFError:
        return False
    return reply in ("y", "yes") or (not reply and default)


def publish():
    clean_revision()
    run("jj", "git", "fetch", "--remote", "origin", "--branch", "main")
    remote_only = "@-..main@origin"
    if changes := jj("log", "--no-graph", "--color", "never", "-r", remote_only,
                     "-T", 'commit_id.short() ++ " " ++ description.first_line() ++ "\\n"'):
        print(f"origin/main has commits not in the deployment target (@-):\n{changes}")
        if not confirm("Rebase local changes onto origin/main first?", default=True):
            raise DeployError("Deployment cancelled; nothing was pushed.")
        run("jj", "rebase", "-r", "main@origin..@", "--onto", "main@origin")
        if jj("log", "--no-graph", "-r", "conflicts() & (main@origin..@)", "-T", "commit_id"):
            raise DeployError("Rebase left conflicts. Resolve them before deploying.")
        if jj("log", "--no-graph", "-r", remote_only, "-T", "commit_id"):
            raise DeployError("Deployment target still does not contain origin/main.")
    revision = clean_revision()
    run("jj", "bookmark", "move", "main", "--to", revision)
    run("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
    # Jujutsu can sign on push, rewriting the commit's Git ID and @-.
    published = clean_revision()
    if published != revision:
        before = jj("log", "--no-graph", "-r", revision, "-T", "change_id")
        after = jj("log", "--no-graph", "-r", published, "-T", "change_id")
        if before != after or jj("diff", "--from", revision, "--to", published, "--summary"):
            raise DeployError("The deployment change or its contents changed while pushing. Review and retry.")
        print(f"Using published revision {published[:12]} (was {revision[:12]} before push).", flush=True)
    if revision_at("main@origin") != published:
        raise DeployError("The deployment revision does not match origin/main after the push.")
    return published


def deploy_host(name, revision):
    if name == LOCAL:
        command = ("nix-rebuild",)
    else:
        if name == "quicksilver":
            ssh = ("tailscale", "ssh", "malakhov@quicksilver", "-o", "BatchMode=yes")
        else:
            probe = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "ilma4@nas.local", "true"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            target = "nas.local" if probe.returncode == 0 else "nas"
            ssh = ("ssh", "-o", "BatchMode=yes", f"ilma4@{target}")
        command = (*ssh, UPDATE)

    for attempt in range(1, 4):
        check_revision(revision)
        print(f"Deploying {name} (attempt {attempt}/3)", flush=True)
        try:
            run(*command)
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            print(f"{name} failed; retrying in 1 second.", file=sys.stderr)
            time.sleep(1)
        else:
            break
    if name == LOCAL:
        # nix-rebuild uses a temporary snapshot with no original Git revision.
        check_revision(revision)
        return revision
    actual = output(*ssh, REVISION)
    if not REV_RE.fullmatch(actual):
        raise DeployError(f"{name} switched but did not report a valid revision.")
    return actual


def public_keys():
    value = json.loads(output("nix", "eval", "--json", "--file", "constants.nix", "main-pub-keys"))
    if not isinstance(value, list) or not value:
        raise DeployError("Expected a non-empty list of main public SSH keys.")
    keys = set()
    for line in value:
        parts = line.split() if isinstance(line, str) else []
        if len(parts) < 2 or not re.fullmatch(r"[a-zA-Z0-9@._+-]+", parts[0]):
            raise DeployError("Invalid public SSH key in constants.nix.")
        kind, blob = parts[:2]
        decoded = base64.b64decode(blob, validate=True)
        # Public SSH blobs start with a length-prefixed key type.
        encoded_kind = kind.encode("ascii")
        if not decoded.startswith(len(encoded_kind).to_bytes(4, "big") + encoded_kind):
            raise DeployError("Public SSH key type does not match its blob.")
        keys.add(f"{kind} {blob}")
    return "".join(f"{key}\n" for key in sorted(keys))


def ssh_command(script, *args):
    return shlex.join(("sh", "-c", script, "sh", *args))


ADD_KEYS = r"""
set -eu
umask 077
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
file="$HOME/.ssh/authorized_keys"
touch "$file"
chmod 600 "$file"
pending=
while read -r kind key; do
    if awk -v kind="$kind" -v key="$key" '
      /^[[:space:]]*#/ { next }
      $1 == kind && $2 == key { present = 1 }
      { for (i = 2; i < NF; i++) if ($i == kind && $(i+1) == key) restricted = 1 }
      END { if (present) exit 0; if (restricted) exit 2; exit 1 }
    ' "$file"; then
        continue
    else
        if [ "$?" -ne 1 ]; then
            echo "Key may have authorization options; refusing to add an unrestricted copy." >&2
            exit 1
        fi
    fi
    pending="$pending$kind $key
"
done
if [ -n "$pending" ]; then
    # Keep any existing final line intact, even if it lacks a newline.
    printf '\n%s' "$pending" >> "$file"
fi
"""


def ssh_target(target, port):
    return (*(("-p", port) if port else ()), "--", target)


def deploy_keys(name, target, port, keys):
    endpoint = ssh_target(target, port)
    if name == "hetzner-keys":
        for key in keys.splitlines():
            run(*STRICT_SSH, *endpoint, "install-ssh-key",
                input=key + "\n", text=True)
    else:
        run(*STRICT_SSH, *endpoint, ssh_command(ADD_KEYS), input=keys, text=True)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def tailscale_fingerprint():
    directory = ROOT / "infra" / "tailscale"
    files = sorted(p for p in directory.iterdir() if p.is_file() and (
        p.name.endswith((".tf", ".tf.json", ".auto.tfvars", ".auto.tfvars.json"))
        or p.name in {".terraform.lock.hcl", "policy.hujson", "terraform.sh"}
        or p.name in {"terraform.tfvars", "terraform.tfvars.json"}
    ))
    # Include variable overrides without saving their values in the cache.
    env = {k: v for k, v in os.environ.items() if k.startswith("TF_VAR_")}
    inputs = {p.name: sha256(p.read_bytes()) for p in files}
    return sha256(json.dumps([inputs, env], sort_keys=True).encode())


def terraform_command(action):
    if any(value and (key.startswith("TF_CLI_ARGS") or key in {"TF_WORKSPACE", "TF_DATA_DIR"})
           for key, value in os.environ.items()):
        raise DeployError("Unset Terraform CLI, workspace and data-directory overrides first.")
    if missing := [tool for tool in ("terraform", "sops") if not shutil.which(tool)]:
        raise DeployError(f"Missing from PATH: {', '.join(missing)}. Run nix develop or reload direnv.")
    return ("./infra/tailscale/terraform.sh", action)


def deploy_tailscale():
    run(*terraform_command("deploy"))


def build_iso(workdir):
    link = workdir / "result"
    if platform.system() == "Darwin":
        snapshot = json.loads(output("nix", "flake", "archive", "--no-update-lock-file",
                                     "--json", "--to", f"ssh://{BUILDER}", "."))["path"]
        tmp = output(*STRICT_SSH, BUILDER, "mktemp -d /tmp/i4-recovery.XXXXXXXX")
        if not re.fullmatch(r"/tmp/i4-recovery\.[a-zA-Z0-9]+", tmp):
            raise DeployError("Unexpected temporary directory on the ISO build host.")
        try:
            build = ("nix", "build", "--no-update-lock-file", f"path:{snapshot}#{ISO_OUTPUT}",
                     "--out-link", tmp + "/result", "--max-jobs", "2", "--cores", "4")
            run(*STRICT_SSH, BUILDER, shlex.join(build))
            run("scp", "-o", "StrictHostKeyChecking=yes", f"{BUILDER}:{tmp}/result/iso/*.iso",
                str(workdir))
        finally:
            try:
                run(*STRICT_SSH, BUILDER, f"rm -rf -- {tmp}")
            except (OSError, subprocess.CalledProcessError) as error:
                print(f"Could not clean ISO staging on {BUILDER}: {error}", file=sys.stderr)
        images = list(workdir.glob("*.iso"))
    else:
        run("nix", "build", "--no-update-lock-file", f".#{ISO_OUTPUT}", "--out-link", str(link))
        images = list((link / "iso").glob("*.iso"))
    if len(images) != 1 or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*\.iso", images[0].name):
        raise DeployError("Expected exactly one ISO with a safe filename.")
    return images[0]


def deploy_recovery(revision):
    with tempfile.TemporaryDirectory(prefix="i4-recovery-") as tmp:
        iso = build_iso(Path(tmp))
        check_revision(revision)
        receiver = (ROOT / "utils" / "deploy-recovery-bazzite.sh").read_text()
        with iso.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            size = os.fstat(stream.fileno()).st_size
            command = shlex.join(("sudo", "-n", "bash", "-c", receiver,
                                  "deploy-recovery-bazzite", digest, str(size)))
            run(*STRICT_SSH, "--", BAZZITE, command, stdin=stream)
        return f"{BAZZITE}:{RECOVERY_PARTITION} (SHA-256 {digest})"


@dataclass(frozen=True)
class Job:
    name: str
    desired: dict[str, str]
    deploy: Callable[[], str | None]


def key_target(name):
    if name == "keenetic-keys":
        if override := os.environ.get("DEPLOY_KEENETIC_SSH"):
            return override, None
        return KEENETIC, "2222"
    return {
        "bazzite-keys": (BAZZITE, None),
        "hetzner-keys": (HETZNER, "23"),
    }[name]


def extra_job(name, revision):
    if name == "tailscale":
        return Job(name, {"config": tailscale_fingerprint()}, deploy_tailscale)
    keys = public_keys()
    desired = {"keys": sha256(keys.encode())}
    if name == "recovery":
        release = output("nix", "eval", "--no-update-lock-file", "--raw",
                         ".#nixosConfigurations.troubleshooting.config.system.nixos.release")
        if not re.fullmatch(r"\d{2}\.\d{2}", release):
            raise DeployError(f"Unexpected NixOS release: {release!r}")
        desired.update(release=release, destination=f"{BAZZITE}:{RECOVERY_PARTITION}")
        return Job(name, desired, lambda: deploy_recovery(revision))
    target, port = key_target(name)
    desired["destination"] = f"{target}:{port}" if name == "keenetic-keys" and port else target
    return Job(name, desired, lambda: deploy_keys(name, target, port, keys))


def cache_file():
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "i4-deploy" / "status.json"


def load_cache(path):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or any(
        not valid_cache_entry(entry)
        for entry in data.values()
    ):
        raise DeployError(f"Invalid deployment cache: {path}")
    return data


def valid_cache_entry(entry):
    if not isinstance(entry, dict) or not {"deployed_at", "observation"}.intersection(entry):
        return False
    if "deployed_at" in entry and not (
        isinstance(entry["deployed_at"], str)
        and isinstance(entry.get("inputs"), dict)
        and isinstance(entry.get("detail", ""), str)
    ):
        return False
    if "observation" not in entry:
        return True
    check = entry["observation"]
    return (
        isinstance(check, dict)
        and isinstance(check.get("checked_at"), str)
        and isinstance(check.get("inputs"), dict)
        and check.get("state") in ("deployed", "pending", "unknown")
        and isinstance(check.get("detail"), str)
    )


def save_entry(path, cache, name, entry):
    updated = {**cache, name: entry}
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(updated, out, indent=2, sort_keys=True)
            out.write("\n")
            out.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    cache.update(updated)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(path, cache, job, revision, detail=None, generation=None):
    entry = {
        "inputs": job.desired,
        "deployed_at": timestamp(),
        "source_revision": revision,
        "detail": detail or "",
    }
    if generation:
        entry["generation"] = generation
    # A new deployment supersedes any previous observation for this target.
    save_entry(path, cache, job.name, entry)


def record_observation(path, cache, job, state, detail):
    check = {"inputs": job.desired, "checked_at": timestamp(), "state": state, "detail": detail}
    entry = dict(cache.get(job.name, {}), observation=check)
    save_entry(path, cache, job.name, entry)
    return check


def matching_observation(job, entry):
    check = (entry or {}).get("observation")
    return check if check and check["inputs"] == job.desired else None


def changes(job, entry):
    return [key for key, value in job.desired.items() if entry["inputs"].get(key) != value]


def offer_reason(job, entry):
    entry = entry or {}
    check = matching_observation(job, entry)
    if check and check["state"] == "deployed":
        return None
    if job.name == "recovery":
        # No baseline means we can't claim a release or SSH key change.
        if "inputs" in entry:
            changed = {"release", "keys"}.intersection(changes(job, entry))
            return ", ".join(sorted(changed)) or None
        return None
    if check and check["state"] == "pending":
        return check["detail"] or "live drift"
    if "inputs" not in entry:
        return "unrecorded"
    return ", ".join(changes(job, entry)) or None


COMMAND_ERRORS = (DeployError, OSError, subprocess.CalledProcessError, ValueError, KeyError)


def current_generation():
    try:
        return os.readlink("/run/current-system")
    except OSError:
        return None


def live_host(job, entry):
    if job.name == LOCAL:
        actual = probe(REVISION).stdout.strip()
        if actual == "null":
            generation = current_generation()
            if entry and generation and entry.get("generation") == generation:
                actual = entry["inputs"].get("revision", "")
            else:
                raise DeployError("active system has no Git revision or matching recorded generation")
    elif job.name == "quicksilver":
        actual = probe("tailscale", "ssh", "malakhov@quicksilver", "-o", "BatchMode=yes",
                       "-o", "ConnectTimeout=5", REVISION).stdout.strip()
    else:
        try:
            actual = probe(*PROBE_SSH, "ilma4@nas.local", REVISION).stdout.strip()
        except DeployError:
            actual = probe(*PROBE_SSH, "ilma4@nas", REVISION).stdout.strip()
    if not REV_RE.fullmatch(actual):
        raise DeployError("active system did not report a Git revision")
    return ("deployed" if actual == job.desired["revision"] else "pending", f"running {actual[:12]}")


def plain_keys(text):
    # Unrestricted OpenSSH keys start with the key type and public blob.
    return {" ".join(line.split()[:2]) for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


def live_authorized_keys(name):
    target, port = key_target(name)
    if name != "hetzner-keys":
        command = ssh_command('file="$HOME/.ssh/authorized_keys"; if [ -e "$file" ]; then cat "$file"; fi')
        return probe(*PROBE_SSH, *ssh_target(target, port), command).stdout
    with tempfile.TemporaryDirectory(prefix="i4-keys-") as tmp:
        path = Path(tmp) / "authorized_keys"
        probe("sftp", "-q", "-b", "-", "-P", port, "-o", "StrictHostKeyChecking=yes",
              "-o", "ConnectTimeout=5", "--", target, input=f'get .ssh/authorized_keys "{path}"\n')
        return path.read_text()


def live_status(job, entry):
    name = job.name
    if name in HOSTS:
        return live_host(job, entry)
    if name in KEY_JOBS:
        missing = plain_keys(public_keys()) - plain_keys(live_authorized_keys(name))
        return ("pending", f"{len(missing)} main key(s) missing") if missing else ("deployed", "")
    if name == "tailscale":
        # Keep the controlling terminal for sudo when the age key is root-only.
        result = probe(*terraform_command("status"), timeout=180, ok=(0, 2),
                       detached=not sys.stdin.isatty())
        return ("pending", "Terraform plan has changes") if result.returncode == 2 else ("deployed", "")

    receiver = (ROOT / "utils" / "deploy-recovery-bazzite.sh").read_text()
    command = shlex.join(("sudo", "-n", "unshare", "--mount", "--propagation", "private",
                          "bash", "-c", receiver, "status-recovery-bazzite"))
    version, boot, keys = probe(*PROBE_SSH, "--", BAZZITE, command, timeout=60).stdout.split("\n", 2)
    release = re.match(r"\d{2}\.\d{2}(?=\.|$)", version)
    if not release or boot not in ("match", "mismatch"):
        raise DeployError("unexpected recovery partition status")
    pending = []
    if release[0] != job.desired["release"]:
        pending.append(f"want {job.desired['release']}")
    actual_keys = "".join(f"{key}\n" for key in sorted(plain_keys(keys)))
    if sha256(actual_keys.encode()) != job.desired["keys"]:
        pending.append("SSH keys differ")
    if boot != "match":
        pending.append("boot entry or files differ")
    return ("pending" if pending else "deployed", "; ".join([version, *pending]))


def show_status(path, cache, *, refresh=False):
    revision = parent_revision()
    print(f"Live status (last success dates from {path})" if refresh
          else f"Cached status (not a live check): {path}", flush=True)
    if jj("diff", "--summary", "--color", "never"):
        print("Working copy is dirty: hosts compare to @-; extras compare to this checkout.")
    failed = False
    for name in (*HOSTS, *EXTRAS):
        entry = cache.get(name, {})
        last = entry.get("deployed_at", "never recorded")
        try:
            job = (Job(name, {"revision": revision}, lambda: None) if name in HOSTS
                   else extra_job(name, revision))
        except COMMAND_ERRORS as error:
            print(f"{name:24} unknown ({error}); last success: {last}", flush=True)
            failed = True
            continue
        if refresh:
            try:
                state, observed = live_status(job, entry)
            except COMMAND_ERRORS as error:
                state, observed = "unknown", str(error)
            check = record_observation(path, cache, job, state, observed)
        else:
            check = matching_observation(job, entry)
        if check:
            detail = f"checked {check['checked_at']}"
            if check["detail"]:
                detail += f" — {check['detail']}"
            print(f"{name:24} {check['state']:30} {last}  {detail}", flush=True)
            failed |= check["state"] == "unknown"
            continue
        if "inputs" not in entry:
            state = "unrecorded"
        elif changed := changes(job, entry):
            state = "pending (" + ", ".join(changed) + ")"
        else:
            state = "deployed"
        detail = f" — {entry['detail']}" if entry and entry.get("detail") else ""
        if "observation" in entry:
            detail += " — latest check used different inputs"
        print(f"{name:24} {state:30} {last}{detail}")
    return int(failed)


def deploy(selection, path, cache):
    revision = publish() if selection in (None, "hosts") else clean_revision()
    failed = False
    if selection in (None, "hosts"):
        for name in HOSTS:
            try:
                actual = deploy_host(name, revision)
                generation = current_generation() if name == LOCAL else None
                record(path, cache, Job(name, {"revision": actual}, lambda: None), actual, actual,
                       generation=generation)
                if actual != revision:
                    raise DeployError(f"switched to {actual}, not requested revision {revision}")
            except COMMAND_ERRORS as error:
                print(f"{name}: {error}", file=sys.stderr)
                failed = True
    if selection == "hosts" or (selection is None and not sys.stdin.isatty()):
        return int(failed)
    names = EXTRAS if selection is None else KEY_JOBS if selection == "keys" else (selection,)
    for name in names:
        try:
            job = extra_job(name, revision)
            if selection is None:
                entry = cache.get(name)
                if not (reason := offer_reason(job, entry)):
                    check = matching_observation(job, entry)
                    if name == "recovery" and "inputs" not in (entry or {}) and not (
                        check and check["state"] == "deployed"
                    ):
                        print("recovery: no baseline; run deploy-all.py recovery for the first upload.")
                    continue
                if not confirm(f"{name} is pending ({reason}). Deploy it now?"):
                    continue
            check_revision(revision)
            detail = job.deploy()
            check_revision(revision)
            if job.desired != extra_job(name, revision).desired:
                raise DeployError("Inputs changed during deployment; success was not recorded.")
            record(path, cache, job, revision, detail)
            print(f"{name}: deployment recorded.")
        except COMMAND_ERRORS as error:
            print(f"{name}: {error}", file=sys.stderr)
            failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", choices=("status", "hosts", "keys", *EXTRAS),
                        help="omit for the host rollout and interactive offers for pending extras")
    parser.add_argument("--refresh", action="store_true", help="probe live targets and update the status cache")
    args = parser.parse_args()
    selection = args.target
    if args.refresh and selection != "status":
        parser.error("--refresh requires status")
    path = cache_file()
    try:
        if selection == "status" and not args.refresh:
            return show_status(path, load_cache(path))
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (path.parent / "deploy.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DeployError("Another deployment or status refresh is already running on this machine.") from error
            if args.refresh:
                return show_status(path, load_cache(path), refresh=True)
            return deploy(selection, path, load_cache(path))
    except COMMAND_ERRORS as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nDeployment interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
