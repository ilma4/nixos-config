#!/usr/bin/env python3
"""Deploy hosts and optional infrastructure; track last successful deployments."""

import argparse
import base64
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from deploy_mux import TAILSCALE_AUTH, WORKER_PENDING, WORKER_UNAVAILABLE, clean_line, color_state, multiplex, target_groups


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_SOURCE = None
GITHUB_KEY_JOB = "github-keys"
KEY_JOBS = ("bc250-keys", "keenetic-keys", "hetzner-keys", GITHUB_KEY_JOB)
KEY_CLEANUP_SUFFIX = "-remove-extra"
KEY_CLEANUP_JOBS = {name + KEY_CLEANUP_SUFFIX: name for name in KEY_JOBS}
ALL_KEY_JOBS = tuple(job for cleanup, add in KEY_CLEANUP_JOBS.items() for job in (add, cleanup))
KEY_SELECTIONS = {"keys": KEY_JOBS, "keys-remove-extra": tuple(KEY_CLEANUP_JOBS)}
EXTRAS = (*ALL_KEY_JOBS, "tailscale", "recovery")
GITHUB_HOST = "github.com"
GITHUB_LOGIN = "ilma4"
GITHUB_KEY_SCOPES = "admin:public_key,admin:ssh_signing_key"
GITHUB_KEY_ENDPOINTS = {
    "authentication": "/user/keys",
    "signing": "/user/ssh_signing_keys",
}
LOCAL = "local:" + socket.gethostname()
BC250_JOB = "bc250"
NIX_HOSTS = (LOCAL, "nas", "quicksilver")
HOSTS = (*NIX_HOSTS, BC250_JOB)
AUDIT_HOSTS = ("msi-modern", "quicksilver", "nas")
AUDIT_CONFIGS = {"zed": AUDIT_HOSTS, "pi": (*AUDIT_HOSTS, "android-vm")}
AUDIT_APPS = tuple(AUDIT_CONFIGS)
TARGET_GROUPS = {
    BC250_JOB: ("bc250", "config"),
    "recovery": ("bc250", "recovery"),
}
BC250 = "ilma4@bc250"
KEENETIC = "admin@192.168.1.1"
RECOVERY_PARTITION = "/dev/nvme0n1p3"
HETZNER = "u478838@u478838.your-storagebox.de"
BUILDER = "msi-modern.local"
ISO_OUTPUT = "packages.x86_64-linux.bc250-recovery-iso"
UPDATE = "sudo -n /run/current-system/sw/bin/update-to-latest.sh"
REVISION = "/run/current-system/sw/bin/i4-revision"
STRICT_SSH = ("ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8")
PROBE_SSH = (*STRICT_SSH, "-o", "BatchMode=yes")
QUICKSILVER_SSH = ("tailscale", "ssh", "malakhov@quicksilver", "-o", "BatchMode=yes")
REV_RE = re.compile(r"[0-9a-f]{40}")
SSH_UNREACHABLE = re.compile(
    r"Could not resolve hostname|Connection (?:refused|timed out|reset|closed)|"
    r"Operation timed out|No route to host|Network is unreachable", re.I
)
STATUS_ERRORS = ("unknown", "unavailable")
TAILSCALE_STATUS_TTL = timedelta(days=30)


class DeployError(Exception):
    pass


class TargetUnavailable(DeployError):
    pass


def ssh_unavailable(args, returncode, stderr=""):
    # OpenSSH uses 255 for transport/authentication errors. SFTP can report
    # connection problems with exit 1 instead, so also use captured diagnostics.
    tailscale_ssh = tuple(args[:2]) == ("tailscale", "ssh")
    if returncode == 255 and (args[0] in ("ssh", "sftp", "scp") or tailscale_ssh):
        return True
    return (args[0] in ("sftp", "scp") or tailscale_ssh) and bool(SSH_UNREACHABLE.search(stderr))


def target_unavailable(error):
    return isinstance(error, TargetUnavailable) or (
        isinstance(error, subprocess.CalledProcessError) and isinstance(error.cmd, (tuple, list))
        and ssh_unavailable(error.cmd, error.returncode)
    )


def run(*args, cwd=None, **kwargs):
    return subprocess.run(args, cwd=ROOT if cwd is None else cwd, check=True, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def probe(*args, input=None, timeout=20, ok=(0,), detached=False, cwd=None, env=None, binary=False):
    kwargs = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        result = subprocess.run(args, cwd=ROOT if cwd is None else cwd, env=env,
                                capture_output=True, text=not binary,
                                timeout=timeout, start_new_session=detached, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise DeployError(f"{args[0]} timed out after {timeout}s") from error
    if result.returncode not in ok:
        stderr = result.stderr.decode(errors="replace") if binary else result.stderr
        lines = stderr.strip().splitlines()
        message = next((line.strip() for line in lines if line.lstrip().lower().startswith("error:")),
                       lines[-1].strip() if lines else f"{args[0]} exited with code {result.returncode}")
        if ssh_unavailable(args, result.returncode, stderr):
            raise TargetUnavailable(next((line for line in lines if SSH_UNREACHABLE.search(line)), message))
        raise DeployError(message)
    return result


def nas_probe(command):
    errors = []
    for host in ("nas.local", "nas"):
        ssh = (*PROBE_SSH, f"ilma4@{host}")
        try:
            return ssh, probe(*ssh, command).stdout.strip()
        except TargetUnavailable as error:
            errors.append(f"{host}: {error}")
    raise TargetUnavailable("NAS SSH failed: " + "; ".join(errors))


def jj(*args):
    return output("jj", *args)


def revision_at(revset):
    revision = jj("log", "--no-graph", "-r", revset, "-T", 'commit_id ++ "\\n"')
    if not REV_RE.fullmatch(revision):
        raise DeployError(f"Expected exactly one commit at {revset}.")
    return revision


def parent_revision():
    return revision_at("@-")


@contextmanager
def temporary_workspace(revision):
    with tempfile.TemporaryDirectory(prefix="i4-deploy-") as tmp:
        directory = Path(tmp).resolve()
        workspace = directory / "checkout"
        name = directory.name
        try:
            run("jj", "workspace", "add", "--colocate", "--sparse-patterns", "full",
                "--name", name, "--revision", revision, str(workspace))
            yield workspace
        finally:
            if (workspace / ".jj").exists():
                run("jj", "--ignore-working-copy", "workspace", "forget", name)


@contextmanager
def revision_workspace(revset):
    global ROOT, WORKSPACE_SOURCE
    revision = revision_at(revset)
    source = ROOT
    with temporary_workspace(revision) as workspace:
        try:
            ROOT, WORKSPACE_SOURCE = workspace, source
            check_revision(revision)
            print(f"Using Jujutsu revision {revision[:12]} in {workspace}", flush=True)
            yield
        finally:
            ROOT, WORKSPACE_SOURCE = source, None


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


def prepare_publish(expected):
    check_revision(expected)
    run("jj", "git", "fetch", "--remote", "origin", "--branch", "main")
    remote_only = "@-..main@origin"
    if changes := jj("log", "--no-graph", "--color", "never", "-r", remote_only,
                     "-T", 'commit_id.short() ++ " " ++ description.first_line() ++ "\\n"'):
        print(f"origin/main has commits not in the deployment target (@-):\n{changes}")
        if WORKSPACE_SOURCE is not None:
            raise DeployError("The selected revision does not contain origin/main. "
                              "Select a newer revision; nothing was pushed.")
        if not confirm("Rebase local changes onto origin/main first?", default=True):
            raise DeployError("Deployment cancelled; nothing was pushed.")
        run("jj", "rebase", "-r", "main@origin..@", "--onto", "main@origin")
        if jj("log", "--no-graph", "-r", "conflicts() & (main@origin..@)", "-T", "commit_id"):
            raise DeployError("Rebase left conflicts. Resolve them before deploying.")
        if jj("log", "--no-graph", "-r", remote_only, "-T", "commit_id"):
            raise DeployError("Deployment target still does not contain origin/main.")
    if clean_revision() != expected:
        raise DeployError("Rebased onto origin/main. Rerun to review the new deployment plan; nothing was pushed.")


def publish(revision):
    check_revision(revision)
    if jj("log", "--no-graph", "-r", "@-..main@origin", "-T", "commit_id"):
        raise DeployError("origin/main advanced since review. Rerun before pushing.")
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
    with (flake_ref(revision) if name == LOCAL else nullcontext()) as flake:
        return switch_host(name, revision, flake)


def switch_host(name, revision, flake):
    if name == LOCAL:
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
    actual = output(REVISION) if name == LOCAL else output(*ssh, REVISION)
    if not REV_RE.fullmatch(actual):
        raise DeployError(f"{name} switched but did not report a valid revision.")
    return actual


def public_keys(attribute="main-pub-keys"):
    value = json.loads(output("nix", "eval", "--json", "--file", "constants.nix", attribute))
    if not isinstance(value, list) or not value:
        raise DeployError(f"Expected a non-empty list of public SSH keys in constants.nix:{attribute}.")
    keys = {}
    for line in value:
        parts = line.strip().split(maxsplit=2) if isinstance(line, str) else []
        if len(parts) < 2 or not re.fullmatch(r"[a-zA-Z0-9@._+-]+", parts[0]):
            raise DeployError("Invalid public SSH key in constants.nix.")
        kind, blob = parts[:2]
        decoded = base64.b64decode(blob, validate=True)
        # Public SSH blobs start with a length-prefixed key type.
        encoded_kind = kind.encode("ascii")
        if not decoded.startswith(len(encoded_kind).to_bytes(4, "big") + encoded_kind):
            raise DeployError("Public SSH key type does not match its blob.")
        key = f"{kind} {blob}"
        if not keys.get(key):
            keys[key] = parts[2] if len(parts) == 3 else ""
    return keys


def key_fingerprint(keys):
    return sha256("".join(f"{key}\n" for key in sorted(keys)).encode())


def ssh_command(script):
    return shlex.join(("sh", "-c", script))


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


def key_label(key, comment=""):
    kind, blob = key.split()
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    label = f"SHA256:{base64.b64encode(digest).decode().rstrip('=')}  {kind}"
    return label + (f"  {comment!r}" if comment else "")


@dataclass(frozen=True)
class AuthorizedKey:
    key: str
    line: str
    options: str = ""
    comment: str = ""

    def label(self, fallback_comment=""):
        return (key_label(self.key, self.comment or fallback_comment)
                + (f"  (options: {self.options!r})" if self.options else ""))


# The leading option field can contain quoted spaces or escaped quotes.
SSH_FIELD = r'(?:[^\s"\\]|\\.|"(?:[^"\\]|\\.)*")+'
SSH_KEY_FIELDS = r"(?P<kind>[a-zA-Z0-9@._+-]+)\s+(?P<blob>[A-Za-z0-9+/]+={0,2})(?:\s+(?P<comment>.*))?\s*"
AUTHORIZED_KEY = re.compile(r"\s*" + SSH_KEY_FIELDS)
RESTRICTED_KEY = re.compile(rf"\s*(?P<options>{SSH_FIELD})\s+" + SSH_KEY_FIELDS)


def authorized_key_entries(text):
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("#"):
            continue
        for pattern in (AUTHORIZED_KEY, RESTRICTED_KEY):
            fields = pattern.fullmatch(line.rstrip("\r\n"))
            if fields is None:
                continue
            kind, blob = fields["kind"], fields["blob"]
            try:
                decoded = base64.b64decode(blob, validate=True)
            except ValueError:
                continue
            if decoded.startswith(len(kind).to_bytes(4, "big") + kind.encode()):
                yield AuthorizedKey(f"{kind} {blob}", line, fields.groupdict().get("options", ""),
                                    fields["comment"] or "")
                break


REPLACE_AUTHORIZED_KEYS = r"""
set -eu
umask 077
file="$HOME/.ssh/authorized_keys"
tmp="$HOME/.ssh/$stage"
[ -f "$file" ] && [ ! -L "$file" ] || {
    echo "authorized_keys is not a regular file; refusing to replace it." >&2
    exit 1
}
mkdir -- "$tmp"
trap 'rm -rf -- "$tmp"' EXIT
# Keenetic's BusyBox has diff but no sha256sum or cmp. Use one byte per
# block to read exactly the expected file size even from a pipe.
dd bs=1 count="$expected_size" of="$tmp/before" 2>/dev/null
cat > "$tmp/authorized_keys"
if [ "$(wc -c < "$tmp/authorized_keys")" -ne "$replacement_size" ]; then
    echo "Incomplete authorized_keys replacement; refusing to replace it." >&2
    exit 1
fi
if ! diff -q "$tmp/before" "$file" >/dev/null; then
    echo "authorized_keys changed since review; refusing to replace it." >&2
    exit 1
fi
mv -f -- "$tmp/authorized_keys" "$file"
"""


def replace_authorized_keys(name, target, port, before, after):
    stage = ".i4-keys-" + uuid4().hex
    if name != "hetzner-keys":
        expected, replacement = before.encode(), after.encode()
        # Keenetic's /bin/sh drops positional arguments after the -c script.
        command = ssh_command(
            f"stage={shlex.quote(stage)}\nexpected_size={len(expected)}\n"
            f"replacement_size={len(replacement)}\n" + REPLACE_AUTHORIZED_KEYS
        )
        probe(*PROBE_SSH, *ssh_target(target, port), command, input=expected + replacement, binary=True)
        return
    remote = f".ssh/{stage}"
    with tempfile.TemporaryDirectory(prefix="i4-keys-") as tmp:
        path = Path(tmp) / "authorized_keys"
        path.write_text(after)
        try:
            storage_sftp(target, port, f'put "{path}" {remote}\nchmod 600 {remote}\n')
            if live_authorized_keys(name) != before:
                raise DeployError("authorized_keys changed since review; refusing to replace it.")
            # SFTP rename must replace atomically or fail. Never unlink the destination first.
            storage_sftp(target, port, f"rename {remote} .ssh/authorized_keys\n")
        except (OSError, DeployError, KeyboardInterrupt):
            try:
                storage_sftp(target, port, f"-rm {remote}\n")
            except (OSError, DeployError) as error:
                print(f"Could not clean up {target}:{remote}: {error}", file=sys.stderr)
            raise


def authorized_key_report(target, keys, before, entries, missing):
    restricted = {entry.key for entry in entries if entry.options}
    lines = [f"SSH keys on {target}:"]
    for key in sorted(missing):
        state = "missing unrestricted entry" if key in restricted else "missing"
        lines.append(f"  {state}: {key_label(key, keys[key])}")
    for entry in entries:
        state = ("restricted" if entry.options else "present") if entry.key in keys else "extra"
        lines.append(f"  {state}: {entry.label(keys.get(entry.key, ''))}")
    noncomment = sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in before.splitlines())
    unparsed = noncomment - len(entries)
    if unparsed:
        lines.append(f"  {unparsed} unrecognized line(s) left unchanged.")
    return "\n".join(lines)


def missing_authorized_keys(keys, entries):
    return keys.keys() - {entry.key for entry in entries if not entry.options}


def extra_key_lines(keys, entries):
    return [entry.line.rstrip("\r\n") for entry in entries if entry.key not in keys]


def review_keys(name, target, keys, *, remove_extra=False):
    before = live_authorized_keys(name)
    entries = list(authorized_key_entries(before))
    missing = missing_authorized_keys(keys, entries)
    print(authorized_key_report(target, keys, before, entries, missing), flush=True)
    if remove_extra:
        extra = [entry for entry in entries if entry.key not in keys]
        approved = [entry.line.rstrip("\r\n") for entry in extra
                    if confirm(f"Remove extra key from {target}: {entry.label()}?")]
        return {"extras": extra_key_lines(keys, entries), "remove": approved}
    if any(entry.options and entry.key in missing for entry in entries):
        raise DeployError("Refusing to add an unrestricted copy of a key with SSH options.")
    return {"before": sha256(before.encode())}


def deploy_keys(name, target, port, keys, review=None):
    review = review or review_keys(name, target, keys)
    before = live_authorized_keys(name)
    if sha256(before.encode()) != review["before"]:
        raise DeployError("authorized_keys changed since review; review a new plan.")
    missing = missing_authorized_keys(keys, authorized_key_entries(before))
    endpoint = ssh_target(target, port)
    if name == "hetzner-keys":
        for key in sorted(missing):
            run(*STRICT_SSH, *endpoint, "install-ssh-key",
                input=key + "\n", text=True)
    elif missing:
        run(*STRICT_SSH, *endpoint, ssh_command(ADD_KEYS),
            input="".join(f"{key}\n" for key in sorted(missing)), text=True)
    return f"added {len(missing)} key(s)"


def remove_extra_keys(name, target, port, keys, review=None):
    review = review or review_keys(name, target, keys, remove_extra=True)
    approved = review["remove"]
    if approved:
        before = live_authorized_keys(name)
        entries = list(authorized_key_entries(before))
        if missing_authorized_keys(keys, entries):
            raise DeployError("Could not verify the configured keys; no extra keys were removed.")
        # A preceding deploy may have added configured keys. The reviewed extra
        # lines, including any duplicates, must still be exactly the same.
        if extra_key_lines(keys, entries) != review["extras"]:
            raise DeployError("Extra key entries changed since review; no extra keys were removed.")
        remaining = Counter(approved)
        after = []
        for line in before.splitlines(keepends=True):
            text = line.rstrip("\r\n")
            if remaining[text]:
                remaining[text] -= 1
            else:
                after.append(line)
        replace_authorized_keys(name, target, port, before, "".join(after))
    return f"removed {len(approved)}, kept {len(review['extras']) - len(approved)} extra"


def github_public_key_pages(endpoint):
    suffix = endpoint.rsplit("/", 1)[-1]
    pages = []
    while True:
        page = len(pages) + 1
        url = f"https://api.github.com/users/{GITHUB_LOGIN}/{suffix}?per_page=100&page={page}"
        request = Request(url, headers={"Accept": "application/vnd.github+json"})
        with urlopen(request, timeout=10) as response:
            pages.append(json.load(response))
            if 'rel="next"' not in response.headers.get("Link", ""):
                return pages


@dataclass(frozen=True)
class GitHubKey:
    id: object
    comment: str = ""


def github_registered_keys(*, api=None):
    registered = {}
    for role, endpoint in GITHUB_KEY_ENDPOINTS.items():
        pages = (github_public_key_pages(endpoint) if api is None
                 else json.loads(api(endpoint, "--paginate", "--slurp")))
        if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
            raise DeployError(f"Unexpected GitHub {role} key list.")
        installed = {}
        for page in pages:
            for entry in page:
                if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
                    raise DeployError(f"Unexpected GitHub {role} key entry.")
                keys = plain_keys(entry["key"])
                if len(keys) != 1:
                    raise DeployError(f"Unexpected GitHub {role} key value.")
                comment = next((fields[2] for line in entry["key"].splitlines()
                                if not line.lstrip().startswith("#")
                                and len(fields := line.split(maxsplit=2)) == 3), "")
                title = entry.get("title")
                if not comment and isinstance(title, str):
                    comment = title
                installed[keys.pop()] = GitHubKey(entry.get("id"), comment)
        registered[role] = installed
    return registered


def github_key_report(desired, registered):
    lines = [
        f"GitHub SSH keys for {GITHUB_LOGIN}@{GITHUB_HOST} (from constants.nix):",
        "  Authentication  Signing  Key",
    ]
    for key in sorted(set(desired).union(*registered.values())):
        found, absent = ("present", "missing") if key in desired else ("extra", "-")
        auth = found if key in registered["authentication"] else absent
        signing = found if key in registered["signing"] else absent
        comments = [
            desired.get(key),
            *(installed[key].comment for installed in registered.values() if key in installed),
        ]
        label = key_label(key) + "".join(f"  {comment!r}" for comment in dict.fromkeys(filter(None, comments)))
        lines.append(f"  {auth:14}  {signing:7}  {label}")
    return "\n".join(lines)


GITHUB_SESSION_UNSET = (
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
    "GH_DEBUG", "DEBUG", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
)


def github_session_settings(directory):
    # Keep both the normal gh login and the normal Git credential helpers untouched.
    return {
        "GH_CONFIG_DIR": str(directory),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "0",
        "GIT_CEILING_DIRECTORIES": str(directory.parent),
    }


def github_session_recovery(directory):
    unset = [arg for name in GITHUB_SESSION_UNSET for arg in ("-u", name)]
    settings = [f"{name}={value}" for name, value in github_session_settings(directory).items()]
    logout = shlex.join(("env", *unset, *settings, "gh", "auth", "logout", "--hostname", GITHUB_HOST))
    return (f"Temporary GitHub login may still be active. To revoke it, run:\n"
            f"  cd {shlex.quote(str(directory))} && {logout}\n"
            f"Remove {directory} only after gh confirms revocation.")


def github_keys_for_update(api):
    login = api("/user", "--jq", ".login").strip()
    if login.lower() != GITHUB_LOGIN:
        raise DeployError(f"Temporary GitHub login is {login!r}; expected {GITHUB_LOGIN!r}.")
    return github_registered_keys(api=api)


def upload_github_keys(keys, api):
    registered = github_keys_for_update(api)
    missing = {role: keys.keys() - installed.keys() for role, installed in registered.items()}
    for role, endpoint in GITHUB_KEY_ENDPOINTS.items():
        for key in sorted(missing[role]):
            title = f"nixos-config {sha256(key.encode())[:12]}"
            api(endpoint, "--method", "POST", "--silent",
                "--raw-field", f"title={title}", "--raw-field", f"key={key}")
        if missing[role]:
            print(f"github-keys: added {len(missing[role])} {role} key(s).", flush=True)
    return "added " + ", ".join(f"{len(absent)} {role}" for role, absent in missing.items())


def remove_github_keys(keys, api, approved):
    registered = github_keys_for_update(api)
    if any(not keys.keys() <= installed.keys() for installed in registered.values()):
        raise DeployError("Could not verify the configured GitHub keys; no extra keys were removed.")
    extras = sum(len(installed.keys() - keys.keys()) for installed in registered.values())
    removed = 0
    for role, key, key_id in approved:
        entry = registered[role].get(key)
        label = key_label(key, entry.comment if entry else "")
        if entry is None or entry.id != key_id:
            print(f"github-keys: {role} key changed since review; left alone: {label}",
                  flush=True)
            continue
        api(f"{GITHUB_KEY_ENDPOINTS[role]}/{key_id}", "--method", "DELETE", "--silent")
        removed += 1
        print(f"github-keys: removed {role} key {label}.", flush=True)
    return f"removed {removed}, kept {extras - removed} extra"


def review_github_keys(keys, *, remove_extra=False):
    directory = (cache_file().parent / "github-auth").resolve()
    if directory.exists():
        raise DeployError(github_session_recovery(directory))
    registered = github_registered_keys()
    print(github_key_report(keys, registered), flush=True)
    desired = keys.keys()
    if not remove_extra:
        return {"complete": all(desired <= installed.keys() for installed in registered.values())}
    approved = []
    extras = 0
    for role, installed in registered.items():
        for key in sorted(installed.keys() - desired):
            extras += 1
            key_id = installed[key].id
            label = key_label(key, installed[key].comment)
            if type(key_id) is not int or key_id <= 0:
                print(f"Cannot safely identify extra {role} key {label}; leaving it alone.", flush=True)
            elif confirm(f"Remove extra GitHub {role} key {label}?"):
                approved.append((role, key, key_id))
    return {"approved": approved, "kept": extras - len(approved)}


def deploy_github_keys(keys, review=None, *, remove_extra=False):
    review = review or review_github_keys(keys, remove_extra=remove_extra)
    directory = (cache_file().parent / "github-auth").resolve()
    if remove_extra:
        if not review["approved"]:
            return f"removed 0, kept {review['kept']} extra"
    elif review["complete"]:
        print("All configured keys are registered; no GitHub login needed.", flush=True)
        return "all configured keys registered"
    if not sys.stdin.isatty():
        raise DeployError("Run this GitHub key target in a terminal to approve the one-time login.")
    if not shutil.which("gh"):
        raise DeployError("GitHub CLI (gh) is required to manage GitHub SSH keys.")

    directory.mkdir(mode=0o700)
    env = {name: value for name, value in os.environ.items() if name not in GITHUB_SESSION_UNSET}
    env.update(github_session_settings(directory))

    def api(endpoint, *args):
        return probe("gh", "api", "--hostname", GITHUB_HOST, endpoint, *args,
                     cwd=directory, env=env).stdout

    try:
        help_text = probe("gh", "auth", "logout", "--help", cwd=directory, env=env).stdout
        if "--no-revoke" not in help_text:
            raise DeployError("Upgrade gh to a version that revokes OAuth tokens on logout.")
        print(f"Approve the one-time GitHub login for {GITHUB_LOGIN}; it will be revoked after the key changes.",
              flush=True)
        run("gh", "auth", "login", "--hostname", GITHUB_HOST, "--web", "--expiring",
            "--git-protocol", "ssh", "--skip-ssh-key", "--insecure-storage",
            "--scopes", GITHUB_KEY_SCOPES, cwd=directory, env=env)
        if remove_extra:
            return remove_github_keys(keys, api, review["approved"])
        return upload_github_keys(keys, api)
    finally:
        # A failed or interrupted login can still have persisted its token.
        if (directory / "hosts.yml").exists():
            try:
                logout = probe("gh", "auth", "logout", "--hostname", GITHUB_HOST,
                               timeout=45, cwd=directory, env=env)
                if "Revoked GitHub CLI OAuth token" not in logout.stderr:
                    raise DeployError("gh did not confirm token revocation.")
                print("Revoked the temporary GitHub login.", flush=True)
            except (DeployError, OSError, KeyboardInterrupt) as error:
                raise DeployError(f"{error}\n{github_session_recovery(directory)}") from error
        shutil.rmtree(directory)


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


def deploy_tailscale(review=None):
    command = (*terraform_command("apply-plan"), review["plan"]) if review else terraform_command("deploy")
    run(*command, env=terraform_environment())


def terraform_environment():
    if WORKSPACE_SOURCE is None:
        return None
    # Keep one local backend and its lock; only the Terraform source is revision-specific.
    state = WORKSPACE_SOURCE / "infra" / "tailscale" / "terraform.tfstate"
    return dict(os.environ, I4_TAILSCALE_STATE_FILE=str(state))


@contextmanager
def flake_ref(revision):
    # Follow the worktree's HEAD without including dirty files.
    checkout = nullcontext(ROOT) if (ROOT / ".git").exists() else temporary_workspace(revision)
    with checkout as workspace:
        yield f"git+{workspace.as_uri()}?ref=HEAD"


def build_iso(workdir, revision):
    link = workdir / "result"
    if platform.system() == "Darwin":
        # Evaluate the Git flake here; send its derivation rather than asking
        # the builder to re-evaluate an archive without Git revision metadata.
        with flake_ref(revision) as flake:
            drv = output("nix", "eval", "--no-update-lock-file", "--raw", f"{flake}#{ISO_OUTPUT}.drvPath")
        run("nix", "copy", "--to", f"ssh://{BUILDER}", drv)
        tmp = output(*STRICT_SSH, BUILDER, "mktemp -d /tmp/i4-recovery.XXXXXXXX")
        if not re.fullmatch(r"/tmp/i4-recovery\.[a-zA-Z0-9]+", tmp):
            raise DeployError("Unexpected temporary directory on the ISO build host.")
        try:
            build = ("nix", "build", f"{drv}^out",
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
        with flake_ref(revision) as flake:
            run("nix", "build", "--no-update-lock-file", f"{flake}#{ISO_OUTPUT}", "--out-link", str(link))
        images = list((link / "iso").glob("*.iso"))
    if len(images) != 1 or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*\.iso", images[0].name):
        raise DeployError("Expected exactly one ISO with a safe filename.")
    return images[0]


def deploy_recovery(revision):
    with tempfile.TemporaryDirectory(prefix="i4-recovery-") as tmp:
        iso = build_iso(Path(tmp), revision)
        check_revision(revision)
        receiver = (ROOT / "utils" / "deploy-recovery-bc250.sh").read_text()
        with iso.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            size = os.fstat(stream.fileno()).st_size
            command = shlex.join(("sudo", "-n", "bash", "-c", receiver,
                                  "deploy-recovery-bc250", digest, str(size)))
            run(*STRICT_SSH, "--", BC250, command, stdin=stream)
        return f"{BC250}:{RECOVERY_PARTITION} (SHA-256 {digest})"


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
            raise DeployError(f"Unsupported BC250 configuration file: {path}")
    if not files:
        raise DeployError(f"No BC250 configuration files in {tree}")
    return files


def bc250_bundle():
    host = ROOT / "hosts" / "bc250"
    payloads = {scope: {"files": bc250_tree(host / scope)} for scope in ("system", "home")}
    profile = "Dell_U2725QE_DisplayP3_v2.icm"
    archive = ROOT / "hosts" / "msi-modern" / f"{profile}.xz"
    try:
        profile_data = lzma.decompress(archive.read_bytes())
    except lzma.LZMAError as error:
        raise DeployError(f"Could not decompress {archive}: {error}") from error
    payloads["home"]["files"][f".local/share/color/icc/{profile}"] = {
        "mode": 0o600, "data": base64.b64encode(profile_data).decode("ascii")
    }
    payloads["system"]["sources"] = {
        path.name: base64.b64encode(path.read_bytes()).decode("ascii")
        for path in (host / "sources/hibernate/keep.rs", host / "sources/codex/transaction.rs")
    }
    return (host / "receive.py").read_text(), {
        scope: json.dumps(payload, sort_keys=True, separators=(",", ":"))
        for scope, payload in payloads.items()
    }


def bc250_request(action, scope, receiver, payload):
    python = ("/usr/bin/python", "-I", "-c", receiver, action, scope)
    command = shlex.join(("sudo", "-n", *python) if scope == "system" else python)
    # The system receiver may need to download and unpack the Rust toolchain.
    timeout = (600 if scope == "system" else 180) if action == "apply" else 20
    result = probe(*PROBE_SSH, "--", BC250, command, input=payload, timeout=timeout)
    return json.loads(result.stdout)


def deploy_bc250(receiver, payloads):
    total = 0
    for scope, payload in payloads.items():
        result = bc250_request("apply", scope, receiver, payload)
        total += result["updated"]
        if result["backup"]:
            print(f"{BC250}: {scope} backup: {result['backup']}", flush=True)
    return f"{BC250}: {total} file(s) updated"


def live_bc250():
    receiver, payloads = bc250_bundle()
    checks = [bc250_request("check", scope, receiver, payload) for scope, payload in payloads.items()]
    drift = [path for check in checks for path in check["drift"]]
    inactive = [unit for check in checks for unit in check.get("inactive", [])]
    pending = []
    if drift:
        preview = ", ".join(drift[:4])
        more = f", and {len(drift) - 4} more" if len(drift) > 4 else ""
        pending.append(f"{len(drift)} file(s) differ: {preview}{more}")
    if inactive:
        pending.append("inactive: " + ", ".join(inactive))
    if pending:
        return "pending", "; ".join(pending)
    return "deployed", "managed files match"


@dataclass(frozen=True)
class Job:
    name: str
    desired: dict[str, str]
    deploy: Callable[..., str | None] | None = None  # Inventories are read-only.
    review: Callable[[], dict] | None = None


def key_target(name):
    if name == "keenetic-keys":
        if override := os.environ.get("DEPLOY_KEENETIC_SSH"):
            return override, None
        return KEENETIC, "2222"
    return {
        "bc250-keys": (BC250, None),
        "hetzner-keys": (HETZNER, "23"),
    }[name]


def extra_job(name, revision):
    if name == BC250_JOB:
        receiver, payloads = bc250_bundle()
        desired = {"receiver": sha256(receiver.encode()), "destination": BC250}
        desired.update({scope: sha256(payload.encode()) for scope, payload in payloads.items()})
        return Job(name, desired, lambda: deploy_bc250(receiver, payloads))
    if name == "tailscale":
        return Job(name, {"config": tailscale_fingerprint()}, deploy_tailscale)
    key_job = KEY_CLEANUP_JOBS.get(name, name)
    remove_extra = name in KEY_CLEANUP_JOBS
    # Distinguish separate actions from cached observations that measured both.
    action = "remove-extra" if remove_extra else "deploy"
    if key_job == GITHUB_KEY_JOB:
        keys = public_keys("github-pub-keys")
        desired = {"keys": key_fingerprint(keys), "destination": f"{GITHUB_LOGIN}@{GITHUB_HOST}", "action": action}
        return Job(name, desired, lambda review=None: deploy_github_keys(keys, review, remove_extra=remove_extra),
                   lambda: review_github_keys(keys, remove_extra=remove_extra))
    keys = public_keys()
    desired = {"keys": key_fingerprint(keys)}
    if name == "recovery":
        with flake_ref(revision) as flake:
            release = output("nix", "eval", "--no-update-lock-file", "--raw",
                             f"{flake}#nixosConfigurations.bc250-recovery.config.system.nixos.release")
        if not re.fullmatch(r"\d{2}\.\d{2}", release):
            raise DeployError(f"Unexpected NixOS release: {release!r}")
        desired.update(release=release, destination=f"{BC250}:{RECOVERY_PARTITION}")
        return Job(name, desired, lambda: deploy_recovery(revision))
    target, port = key_target(key_job)
    desired.update(action=action, destination=f"{target}:{port}" if key_job == "keenetic-keys" and port else target)
    apply = remove_extra_keys if remove_extra else deploy_keys
    return Job(name, desired, lambda review=None: apply(key_job, target, port, keys, review),
               lambda: review_keys(key_job, target, keys, remove_extra=remove_extra))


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
        and check.get("state") in ("deployed", "pending", "reported", *STATUS_ERRORS)
        and isinstance(check.get("detail"), str)
    )


def save_entry(path, cache, name, entry):
    # The coordinator holds the outer deployment lock. Between its workers,
    # serialize read/merge/replace, not the deployments themselves.
    with (path.parent / "cache.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        updated = {**load_cache(path), name: entry}
        write_cache(path, updated)
    cache.update(updated)


def write_cache(path, updated):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(updated, out, indent=2, sort_keys=True)
            out.write("\n")
            out.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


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


def quicksilver_probe(remote_command):
    command = (*QUICKSILVER_SSH, "-o", "ConnectTimeout=5", remote_command)
    interactive = sys.stdin.isatty()
    auth_help = "Tailscale SSH login required; run `tailscale ssh malakhov@quicksilver true` interactively and retry."
    # SSH writes its browser challenge to stderr and then waits. Keep stdout
    # for the revision, but relay the challenge while the connection is alive.
    with subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL,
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
                        raise TargetUnavailable(auth_help)
                    auth = True
                    deadline = time.monotonic() + 180
                if finished:
                    if auth:
                        raise TargetUnavailable(auth_help)
                    if ssh_unavailable(command, proc.returncode, message):
                        raise TargetUnavailable(message or "Quicksilver SSH connection failed")
                    raise DeployError(message or f"Quicksilver SSH exited with code {proc.returncode}")
                if time.monotonic() >= deadline:
                    if auth:
                        raise TargetUnavailable(auth_help)
                    raise DeployError("Quicksilver SSH check timed out after 20s")
        finally:
            if not finished:
                # The Tailscale wrapper may have started an SSH proxy too.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def quicksilver_revision():
    return quicksilver_probe(REVISION)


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
        actual = quicksilver_revision()
    else:
        _, actual = nas_probe(REVISION)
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
        return probe(*PROBE_SSH, *ssh_target(target, port), command, binary=True).stdout.decode()
    with tempfile.TemporaryDirectory(prefix="i4-keys-") as tmp:
        path = Path(tmp) / "authorized_keys"
        storage_sftp(target, port, f'get .ssh/authorized_keys "{path}"\n')
        return path.read_bytes().decode()


def storage_sftp(target, port, commands):
    return probe("sftp", "-q", "-b", "-", "-P", port, "-o", "StrictHostKeyChecking=yes",
                 "-o", "ConnectTimeout=5", "--", target, input=commands)


def audit_targets(apps):
    local = local_output()
    return tuple(f"{LOCAL if config == local else config}-{app}" for app in apps for config in AUDIT_CONFIGS[app])


def local_output():
    return "quicksilver" if platform.system() == "Darwin" else LOCAL.removeprefix("local:").split(".")[0]


def is_audit(name):
    host, _, app = name.rpartition("-")
    return (local_output() if host == LOCAL else host) in AUDIT_CONFIGS.get(app, ())


def deployment_groups():
    return {
        **TARGET_GROUPS,
        **{name: (name.removesuffix("-keys"), "deploy keys") for name in KEY_JOBS},
        **{name: (add.removesuffix("-keys"), "remove extra") for name, add in KEY_CLEANUP_JOBS.items()},
        **{host: (host, "config") for host in NIX_HOSTS},
        **{name: tuple(name.rsplit("-", 1)) for name in audit_targets(AUDIT_APPS)},
    }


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


def audit_settings(config, user, app, revision):
    outputs = "darwinConfigurations" if config == "quicksilver" else "nixosConfigurations"
    with flake_ref(revision) as flake:
        result = probe("nix", "eval", "--no-update-lock-file", "--json",
                       f"{flake}&rev={revision}#{outputs}.{config}.config.home-manager.users.{user}",
                       "--apply", AUDIT_SETTINGS[app], timeout=60)
    return json.loads(result.stdout)


def audit_probe(host, user, home, app, settings):
    script = Path(__file__).with_name("deploy_inventory.py").read_text()
    args = ("-c", script, app, json.dumps(settings))
    if host == LOCAL:
        if Path(home).resolve() != Path.home().resolve():
            raise TargetUnavailable(f"Run this audit as {user} (configured home: {home})")
        return probe(sys.executable, *args).stdout
    path = f"{home}/.nix-profile/bin:/etc/profiles/per-user/{user}/bin:/run/current-system/sw/bin:/usr/bin:/bin"
    remote = ("env", f"PATH={path}", "python3", *args)
    command = shlex.join(remote)
    if host == "quicksilver":
        return quicksilver_probe(command)
    if host == "android-vm":
        if platform.system() != "Darwin" or not shutil.which("limactl"):
            raise TargetUnavailable("Run this audit from the Android VM or its macOS Lima host")
        lima_env = dict(os.environ, LIMA_HOME=os.environ.get("LIMA_HOME") or "/Volumes/Extra/android-lima")
        try:
            status = probe("limactl", "list", "--format", "{{.Status}}", "android", env=lima_env).stdout.strip()
        except DeployError as error:
            raise TargetUnavailable(f"Cannot locate the Android Lima VM: {error}") from error
        if status != "Running":
            raise TargetUnavailable("The Android Lima VM is not running or is not accessible to this user")
        return probe("limactl", "shell", "--start=false", "--workdir", "/", "android", "--", *remote,
                     env=lima_env).stdout
    try:
        return probe(*PROBE_SSH, "--", f"{user}@{host}.local", command).stdout
    except TargetUnavailable:
        return probe(*PROBE_SSH, "--", f"{user}@{host}", command).stdout


def live_audit(name, revision):
    host, app = name.rsplit("-", 1)
    config = local_output() if host == LOCAL else host
    user = "malakhov" if config == "quicksilver" else "ilma4"
    settings = audit_settings(config, user, app, revision)
    if settings is None:
        return "reported", f"{app} is not enabled for {user}"
    root, items = json.loads(audit_probe(host, user, settings["home"], app, settings))
    count = sum(map(len, items.values()))
    lines = [f"{category}: {clean_line(item)}" for category, values in items.items() for item in values]
    detail = f"{count} unmanaged item(s) in {clean_line(root)}" if count else "No unmanaged items found"
    if lines:
        print("\n".join(lines), flush=True)
    return "reported", "\n".join([detail, *lines])


def live_status(job, entry):
    name = job.name
    if name == BC250_JOB:
        return live_bc250()
    if name in NIX_HOSTS:
        return live_host(job, entry)
    if is_audit(name):
        return live_audit(name, job.desired["revision"])
    key_job = KEY_CLEANUP_JOBS.get(name, name)
    remove_extra = name in KEY_CLEANUP_JOBS
    if key_job == GITHUB_KEY_JOB:
        keys = public_keys("github-pub-keys")
        registered = github_registered_keys()
        if remove_extra:
            extras = sum(len(installed.keys() - keys.keys()) for installed in registered.values())
            detail = f"{extras} extra registration(s) available for review" if extras else ""
        else:
            missing = {role: len(keys.keys() - installed.keys()) for role, installed in registered.items()}
            counts = ", ".join(f"{count} {role}" for role, count in missing.items() if count)
            detail = f"missing registrations: {counts}" if counts else ""
        if detail:
            print(github_key_report(keys, registered), flush=True)
            return "pending", detail
        return "deployed", ""
    if key_job in KEY_JOBS:
        keys = public_keys()
        before = live_authorized_keys(key_job)
        entries = list(authorized_key_entries(before))
        missing = missing_authorized_keys(keys, entries)
        if remove_extra:
            extras = sum(entry.key not in keys for entry in entries)
            detail = f"{extras} extra key(s) available for review" if extras else ""
        else:
            detail = f"{len(missing)} main key(s) missing" if missing else ""
        if detail:
            print(authorized_key_report(job.desired["destination"], keys, before, entries, missing), flush=True)
            return "pending", detail
        return "deployed", ""
    if name == "tailscale":
        # Keep the controlling terminal for sudo when the age key is root-only.
        result = probe(*terraform_command("status"), timeout=180, ok=(0, 2),
                       detached=not sys.stdin.isatty(), env=terraform_environment())
        return ("pending", "Terraform plan has changes") if result.returncode == 2 else ("deployed", "")

    receiver = (ROOT / "utils" / "deploy-recovery-bc250.sh").read_text()
    command = shlex.join(("sudo", "-n", "unshare", "--mount", "--propagation", "private",
                          "bash", "-c", receiver, "status-recovery-bc250"))
    version, boot, before = probe(*PROBE_SSH, "--", BC250, command, timeout=60).stdout.split("\n", 2)
    release = re.match(r"\d{2}\.\d{2}(?=\.|$)", version)
    if not release or boot not in ("match", "mismatch"):
        raise DeployError("unexpected recovery partition status")
    pending = []
    if release[0] != job.desired["release"]:
        pending.append(f"want {job.desired['release']}")
    if key_fingerprint(plain_keys(before)) != job.desired["keys"]:
        pending.append("SSH keys differ")
        keys = public_keys()
        entries = list(authorized_key_entries(before))
        missing = keys.keys() - {entry.key for entry in entries if not entry.options}
        print(authorized_key_report(f"{BC250}:{RECOVERY_PARTITION}", keys, before, entries, missing), flush=True)
    if boot != "match":
        pending.append("boot entry or files differ")
    return ("pending" if pending else "deployed", "; ".join([version, *pending]))


def target_job(name, revision):
    if name in NIX_HOSTS:
        return Job(name, {"revision": revision}, lambda: deploy_host(name, revision))
    if is_audit(name):
        return Job(name, {"revision": revision})
    return extra_job(name, revision)


def refresh_job(path, cache, job):
    try:
        state, detail = live_status(job, cache.get(job.name, {}))
    except COMMAND_ERRORS as error:
        state, detail = ("unavailable" if target_unavailable(error) else "unknown"), str(error)
    return record_observation(path, cache, job, state, detail)


def status_row(name, last, state, detail="", *, checked_at=None, reason=""):
    label = f"{state} ({reason})" if reason else state
    label = color_state(state, f"{label:30}")
    if checked_at:
        detail = f"checked {checked_at}" + (f" — {detail}" if detail else "")
    return f"{name:24} {label} {last}" + (f"  {detail}" if detail else "")


def summary_targets(names):
    for group, members in target_groups(names, deployment_groups()):
        # A standalone config doesn't need a redundant heading and child row.
        if group and members != [(group, "config")]:
            print(f"{group}:", flush=True)
            yield from ((name, f"  {label}") for name, label in members)
        else:
            yield from ((name, name) for name, _ in members)


def print_status(name, last, state, detail="", **kwargs):
    first, *rest = detail.splitlines() or [""]
    print(status_row(name, last, state, first, **kwargs), flush=True)
    for line in rest:
        print(f"    {line}", flush=True)


def refresh_worker(plan, path, revision, name):
    last = "read-only" if is_audit(name) else "never recorded"
    print(f"Checking {name}…", flush=True)
    try:
        cache = load_cache(path)
        last = cache.get(name, {}).get("deployed_at", last)
        job = target_job(name, revision)
        check = refresh_job(path, cache, job)
    except COMMAND_ERRORS as error:
        check = {"state": "unavailable" if target_unavailable(error) else "unknown", "detail": str(error)}
    state, detail = check["state"], check["detail"]
    result_file(plan, name).write_text(json.dumps(dict(check, last=last)))
    print(f"{name}: {detail.splitlines()[0] if detail else state}", flush=True)
    return {"unknown": 1, "unavailable": WORKER_UNAVAILABLE, "pending": WORKER_PENDING}.get(state, 0)


def cached_tailscale_check(revision, entry):
    if not entry:
        return None
    try:
        job = target_job("tailscale", revision)
    except COMMAND_ERRORS:
        return None  # Let the worker report the error.
    check = matching_observation(job, entry)
    # A successful apply clears the old observation and is a fresh baseline.
    if "observation" not in entry and entry.get("inputs") == job.desired:
        check = {"inputs": job.desired, "checked_at": entry["deployed_at"], "state": "deployed", "detail": ""}
    if not check or check["state"] not in ("deployed", "pending"):
        return None
    try:
        checked_at = datetime.fromisoformat(check["checked_at"])
    except ValueError:
        return None
    if checked_at.tzinfo is None:
        return None
    age = datetime.now(timezone.utc) - checked_at
    if timedelta(0) <= age < TAILSCALE_STATUS_TTL:
        return dict(check, last=entry.get("deployed_at", "never recorded"), cached=True)
    return None


def check_targets(names, revision, path, cache, *, reuse_tailscale=False):
    checks = dict.fromkeys(names)
    if reuse_tailscale and "tailscale" in checks:
        checks["tailscale"] = cached_tailscale_check(revision, cache.get("tailscale"))
    deps = {name: [] for name, check in checks.items() if check is None}
    if not deps:
        return checks
    with tempfile.TemporaryDirectory(prefix="i4-status-") as tmp:
        plan = Path(tmp) / "plan.json"
        states = run_workers(plan, path, revision, deps, [], operation="refresh")
        cache.update(load_cache(path))
        for name in deps:
            result = result_file(plan, name)
            last = cache.get(name, {}).get("deployed_at", "read-only" if is_audit(name) else "never recorded")
            if result.exists():
                check = json.loads(result.read_text())
                if states[name] not in ("completed", "pending") and check["state"] not in STATUS_ERRORS:
                    check = dict(last=last, state="unknown", detail="worker did not finish the check")
                checks[name] = check
            else:
                checks[name] = dict(last=last, state="unknown", detail="worker produced no result")
    return checks


def show_status(path, cache, *, refresh=False, audit=None):
    revision = parent_revision()
    names = audit_targets((audit,) if audit else AUDIT_APPS)
    if not audit:
        names = (*HOSTS, *EXTRAS, *names)
    print(f"Live status (last success dates from {path})" if refresh
          else f"Cached status (not a live check): {path}", flush=True)
    if jj("diff", "--summary", "--color", "never"):
        print("Working copy is dirty: Nix hosts and the recovery release use @-; other inputs use this checkout.")
    if refresh:
        checks = check_targets(names, revision, path, cache)
        print("\nLive status summary:")
        for name, label in summary_targets(checks):
            check = checks[name]
            print_status(label, check["last"], check["state"], check["detail"], checked_at=check.get("checked_at"))
        return int(any(check["state"] in STATUS_ERRORS for check in checks.values()))
    failed = False
    for name, label in summary_targets(names):
        entry = cache.get(name, {})
        last = entry.get("deployed_at", "read-only" if is_audit(name) else "never recorded")
        try:
            job = target_job(name, revision)
        except COMMAND_ERRORS as error:
            print(status_row(label, last, "unknown", str(error)), flush=True)
            failed = True
            continue
        check = matching_observation(job, entry)
        if check:
            print_status(label, last, check["state"], check["detail"], checked_at=check["checked_at"])
            failed |= check["state"] in STATUS_ERRORS
            continue
        reason = ""
        if "inputs" not in entry:
            state = "unrecorded"
        elif changed := changes(job, entry):
            state, reason = "pending", ", ".join(changed)
        else:
            state = "deployed"
        detail = entry.get("detail", "")
        if "observation" in entry:
            detail = " — ".join(filter(None, (detail, "latest check used different inputs")))
        print(status_row(label, last, state, detail, reason=reason))
    return int(failed)


def deployment_plan(names, revision, path, cache, summary, *, refresh=False):
    candidates = []
    print(f"Checking deployment targets for {revision[:12]}:", flush=True)
    checks = check_targets(names, revision, path, cache, reuse_tailscale=not refresh)
    for name, check in checks.items():
        state, detail = check["state"], check["detail"]
        if is_audit(name):
            summary.append((name, state, detail))
            continue
        if "inputs" in check and (state == "pending" or (state == "unknown" and name == LOCAL)):
            try:
                job = target_job(name, revision)
                if job.desired != check["inputs"]:
                    raise DeployError("Inputs changed after the live check; rerun before deploying this target.")
            except COMMAND_ERRORS as error:
                state, detail = "unknown", str(error)
            else:
                if state == "unknown":
                    # Offer a local rebuild even if its active revision is unknown.
                    candidates.append(job)
                    detail += "; can rebuild to establish a baseline"
                elif offer_reason(job, cache[name]):
                    candidates.append(job)
                else:
                    detail += "; not offered automatically (use the explicit recovery command)"
        elif state == "unavailable":
            summary.append((name, state, detail))
        source = f" (cached, {check['checked_at']})" if check.get("cached") else ""
        print(f"  {name}: {color_state(state, state)}{source}" + (f" — {detail}" if detail else ""), flush=True)
    return candidates


def apply_job(name, desired, revision, path, cache, review):
    check_revision(revision)
    current = target_job(name, revision)
    if current.deploy is None:
        raise DeployError(f"{name} is read-only")
    if current.desired != desired and name not in NIX_HOSTS:
        raise DeployError("Inputs changed since the plan. Review a new plan before deploying.")
    detail = current.deploy() if review is None else current.deploy(review)
    if name in NIX_HOSTS:
        generation = current_generation() if name == LOCAL else None
        actual = Job(name, {"revision": detail}, current.deploy)
        record(path, cache, actual, detail, detail, generation=generation)
        if detail != revision:
            raise DeployError(f"switched to {detail}, not requested revision {revision}")
    else:
        check_revision(revision)
        if current.desired != extra_job(name, revision).desired:
            raise DeployError("Inputs changed during deployment; success was not recorded.")
        record(path, cache, current, revision, detail)
        print(f"{name}: deployment recorded.")
    return detail


def deploy(selection, path, cache, *, yes=False, refresh=False):
    summary = []
    try:
        return deploy_targets(selection, path, cache, yes, summary, refresh=refresh)
    except COMMAND_ERRORS as error:
        summary.append(("deployment", "unavailable" if target_unavailable(error) else "failed", str(error)))
        raise
    except KeyboardInterrupt:
        summary.append(("deployment", "interrupted", "see output above for any partial changes"))
        raise
    finally:
        print("\nDeployment summary:", flush=True)
        results = {name: (state, detail) for name, state, detail in summary}
        for name, label in summary_targets(results):
            state, detail = results[name]
            lines = str(detail).splitlines() if detail else []
            print(f"{label:24} {color_state(state, state)}" + (f" — {lines[0]}" if lines else ""), flush=True)
            for line in lines[1:]:
                print(f"  {'':24}   {line}", flush=True)
        if not summary:
            print("  Nothing deployed.", flush=True)


def deploy_targets(selection, path, cache, yes, summary, *, refresh=False):
    revision = clean_revision()
    if selection in (None, "deploy", "hosts"):
        names = HOSTS if selection == "hosts" else (*HOSTS, *EXTRAS, *audit_targets(AUDIT_APPS))
        # Don't start a second switch via SSH when running on that host.
        local_host = LOCAL.removeprefix("local:").split(".")[0]
        names = [name for name in names if name not in NIX_HOSTS or name != local_host]
        candidates = deployment_plan(names, revision, path, cache, summary, refresh=refresh)
        if candidates and not (yes or sys.stdin.isatty()):
            raise DeployError("No changes applied. Use a terminal to approve the plan, or hosts --yes.")
        jobs = []
        for job in candidates:
            if job.name in KEY_CLEANUP_JOBS:
                target = KEY_CLEANUP_JOBS[job.name].removesuffix("-keys")
                approved = confirm(f"Review extra keys on {target} for removal?", default=False)
            else:
                approved = yes or confirm(f"Deploy {job.name}?", default=job.name != "recovery")
            if approved:
                jobs.append(job)
            else:
                summary.append((job.name, "skipped", "not approved"))
        if not jobs:
            print("Nothing selected; nothing was pushed or deployed.")
            return 0
    else:
        names = KEY_SELECTIONS.get(selection, (selection,))
        jobs = [extra_job(name, revision) for name in names]
    check_revision(revision)
    with tempfile.TemporaryDirectory(prefix="i4-deploy-plan-") as tmp:
        return execute_plan(jobs, revision, path, cache, summary, Path(tmp))


PUSH = "origin/main"


def nas_uses_laptop():
    store = "ssh-ng://nix-builder@msi-modern.local?ssh-key=/run/secrets/nas-msi-modern-builder-ssh-key"
    try:
        probe(*PROBE_SSH, "ilma4@nas.local",
              shlex.join(("sudo", "-n", "nix", "store", "info", "--store", store)), timeout=10)
        return True
    except DeployError as error:
        print(f"NAS builder unavailable ({error}); not ordering the two builds.")
        return False


def execute_plan(jobs, revision, path, cache, summary, directory):
    deps = {}
    push = any(job.name in NIX_HOSTS for job in jobs)
    if push:
        prepare_publish(revision)
        deps[PUSH] = [GITHUB_KEY_JOB] if any(job.name == GITHUB_KEY_JOB for job in jobs) else []
    specs = {}
    for job in jobs:
        review = job.review() if job.review else None
        if job.name == "tailscale":
            saved = directory / "terraform.plan"
            run(*terraform_command("save-plan"), str(saved), env=terraform_environment())
            if not confirm("Apply this Tailscale plan?", default=True):
                summary.append((job.name, "skipped", "plan not approved"))
                continue
            review = {"plan": str(saved)}
        # A signed push can rewrite @-. Keep revision-sensitive work on one side
        # of this barrier, including extras that check the revision after apply.
        deps[job.name] = [PUSH] if push and job.name != GITHUB_KEY_JOB else []
        specs[job.name] = [job.desired, review]
    if not deps:
        return 0
    # Install and verify the replacement keys before retiring any extras.
    for cleanup, add in KEY_CLEANUP_JOBS.items():
        if cleanup in deps and add in deps:
            deps[cleanup].append(add)
    if LOCAL.split(".")[0] == "local:msi-modern" and LOCAL in deps and "nas" in deps and nas_uses_laptop():
        deps["nas"].append(LOCAL)
    nas = LOCAL if LOCAL.split(".")[0] == "local:nas" else "nas"
    if nas in deps and "tailscale" in deps:
        # Route/ACL changes must precede NAS advertisement (infra/tailscale/README.md).
        deps[nas].append("tailscale")
    plan = directory / "plan.json"
    states = run_workers(plan, path, revision, deps, summary, operation="deploy", specs=specs)
    cache.update(load_cache(path))
    for name, state in states.items():
        detail = result_file(plan, name)
        summary.append((name, state, detail.read_text() if detail.exists() else
                        "prerequisite failed" if state == "blocked" else ""))
    return int(any(state != "completed" for state in states.values()))


def result_file(plan, name):
    return plan.parent / (name.replace("/", "-") + ".result")


def run_workers(plan, path, revision, deps, history, *, operation, specs=None):
    plan.write_text(json.dumps(dict(root=str(ROOT), source=str(WORKSPACE_SOURCE or ""),
                                    revision=revision, cache=str(path), operation=operation, specs=specs)))
    commands = {name: [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", str(plan), name]
                for name in deps}
    return multiplex(commands, deps, history, groups=deployment_groups())


def worker(plan, name):
    global ROOT, WORKSPACE_SOURCE
    data = json.loads(plan.read_text())
    ROOT = Path(data["root"])
    WORKSPACE_SOURCE = Path(data["source"]) if data["source"] else None
    revision = data["revision"]
    path = Path(data["cache"])
    if data["operation"] == "refresh":
        return refresh_worker(plan, path, revision, name)
    if data["operation"] != "deploy":
        raise DeployError("Unknown worker operation")
    try:
        if name == PUSH:
            detail = publish(revision)
        else:
            published = result_file(plan, PUSH)
            if published.exists():
                revision = published.read_text()
            desired, review = data["specs"][name]
            detail = apply_job(name, desired, revision, path, load_cache(path), review) or ""
    except COMMAND_ERRORS as error:
        unavailable = target_unavailable(error)
        detail = "SSH connection or access failed; see job output." if unavailable and (
            isinstance(error, subprocess.CalledProcessError)
        ) else str(error)
        result_file(plan, name).write_text(detail)
        print(detail, file=sys.stderr)
        return WORKER_UNAVAILABLE if unavailable else 1
    result_file(plan, name).write_text(detail)
    if detail:
        print(detail, flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?",
                        choices=("status", "deploy", "hosts", BC250_JOB, *KEY_SELECTIONS, *EXTRAS, *AUDIT_APPS),
                        help="use 'deploy' or omit to check all targets; audit commands are read-only")
    parser.add_argument("--refresh", action="store_true",
                        help="check live status or force a live Tailscale check during deployment preflight")
    parser.add_argument("--yes", action="store_true",
                        help="approve the host-only plan; extra keys always require individual approval")
    revision = parser.add_mutually_exclusive_group()
    revision.add_argument("--revision", metavar="REVSET",
                          help="run in a temporary workspace at the selected Jujutsu revision")
    revision.add_argument("--parent", dest="revision", action="store_const", const="@-",
                          help="alias for --revision @-")
    args = parser.parse_args()
    selection = args.target
    if args.refresh and selection not in (None, "status", "deploy"):
        parser.error("--refresh is only supported with status or deploy")
    if args.yes and selection not in ("hosts", *KEY_SELECTIONS, *ALL_KEY_JOBS):
        parser.error("--yes requires hosts or a key target")
    path = cache_file()
    checkout = revision_workspace(args.revision) if args.revision is not None else nullcontext()
    try:
        if selection == "status" and not args.refresh and args.revision is None:
            return show_status(path, load_cache(path))
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (path.parent / "deploy.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DeployError("Another deployment or status refresh is already running on this machine.") from error
            with checkout:
                if selection == "status":
                    return show_status(path, load_cache(path), refresh=args.refresh)
                if selection in AUDIT_APPS:
                    return show_status(path, load_cache(path), refresh=True, audit=selection)
                return deploy(selection, path, load_cache(path), yes=args.yes, refresh=args.refresh)
    except COMMAND_ERRORS as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nDeployment interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        sys.exit(worker(Path(sys.argv[2]), sys.argv[3]))
    sys.exit(main())
