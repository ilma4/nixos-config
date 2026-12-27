import base64
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from uuid import uuid4

import deploy_config as cfg
import deploy_core as core


KEY_SETTINGS = "builtins.intersectAttrs { main-pub-keys = null; github-pub-keys = null; protected-ssh-keys = null; }"


def _batch_key_settings():
    try:
        return json.loads(core.probe("nix", "eval", "--json", "--file", "constants.nix",
                                     "--apply", KEY_SETTINGS).stdout)
    except core.COMMAND_ERRORS:
        # A broken attribute must not prevent unrelated targets from checking.
        # Share the fallback decision so workers don't retry the whole batch.
        return None


def _key_setting(attribute):
    settings = core.worker_input_snapshot("ssh-keys", _batch_key_settings)
    if settings is not None and attribute in settings:
        return settings[attribute]
    return json.loads(core.output("nix", "eval", "--json", "--file", "constants.nix", attribute))


def public_keys(attribute="main-pub-keys", shared=None):
    def load():
        value = _key_setting(attribute)
        if not isinstance(value, list) or not value:
            raise core.DeployError(f"Expected a non-empty list of public SSH keys in constants.nix:{attribute}.")
        return parse_public_keys(value)
    return core.cached(shared, ("public_keys", attribute), load)


def _protected_keys_raw(shared=None):
    def load():
        value = _key_setting("protected-ssh-keys")
        if not isinstance(value, dict) or not set(value) <= set(cfg.KEY_JOBS) - {cfg.GITHUB_KEY_JOB}:
            raise core.DeployError("Expected protected SSH keys by device target in constants.nix:protected-ssh-keys.")
        return value
    return core.cached(shared, ("protected_raw",), load)


def protected_keys(name, shared=None):
    value = _protected_keys_raw(shared)
    lines = value.get(name, [])
    if not isinstance(lines, list):
        raise core.DeployError(f"Expected a list of protected SSH keys for {name}.")
    keys = {}
    for line in lines:
        entries = list(authorized_key_entries(line)) if isinstance(line, str) and len(line.splitlines()) == 1 else []
        if len(entries) != 1 or not entries[0].options or entries[0].key in keys or line != line.strip():
            raise core.DeployError(f"Expected unique, restricted authorized_keys entries for {name}.")
        entry = entries[0]
        keys[entry.key] = entry
    return keys


def parse_public_keys(value):
    keys = {}
    for line in value:
        parts = line.strip().split(maxsplit=2) if isinstance(line, str) else []
        if len(parts) < 2 or not re.fullmatch(r"[a-zA-Z0-9@._+-]+", parts[0]):
            raise core.DeployError("Invalid public SSH key in constants.nix.")
        kind, blob = parts[:2]
        decoded = base64.b64decode(blob, validate=True)
        # Public SSH blobs start with a length-prefixed key type.
        encoded_kind = kind.encode("ascii")
        if not decoded.startswith(len(encoded_kind).to_bytes(4, "big") + encoded_kind):
            raise core.DeployError("Public SSH key type does not match its blob.")
        key = f"{kind} {blob}"
        if not keys.get(key):
            keys[key] = parts[2] if len(parts) == 3 else ""
    return keys


def key_fingerprint(keys):
    return core.sha256("".join(f"{key}\n" for key in sorted(keys)).encode())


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


# Hetzner's install-ssh-key adds a second, unrestricted RFC4716 representation.
RFC4716_KEY = re.compile(
    r"^---- BEGIN SSH2 PUBLIC KEY ----[ \t]*\r?\n"
    r"(?P<body>(?:(?!---- END SSH2 PUBLIC KEY ----)[^\n]*\n)*)"
    r"---- END SSH2 PUBLIC KEY ----[ \t]*(?:\r?\n|$)", re.MULTILINE
)


def rfc4716_blob(body):
    payload = []
    continuation = False
    for line in body.splitlines():
        if continuation or re.match(r"[A-Za-z0-9-]+:", line):
            continuation = line.endswith("\\")
        else:
            payload.append(line.strip())
    return "".join(payload)


def protected_key_plan(before, protected):
    if not protected:
        return before, set()
    blobs = {key.split()[1]: key for key in protected}
    updates = set()

    def remove_unrestricted_block(match):
        key = blobs.get(rfc4716_blob(match["body"]))
        if key is None:
            return match[0]
        updates.add(key)
        return ""

    before = RFC4716_KEY.sub(remove_unrestricted_block, before)
    kept = set()
    after = []
    for line in before.splitlines(keepends=True):
        entry = next(authorized_key_entries(line), None)
        if entry is not None and entry.key in protected:
            if not entry.options:
                updates.add(entry.key)
                continue
            if entry.options != protected[entry.key].options:
                raise core.DeployError(f"Protected key has different SSH options: {entry.label()}; refusing to replace it.")
            kept.add(entry.key)
        after.append(line)
    result = "".join(after)
    missing = protected.keys() - kept
    if missing:
        if result and not result.endswith("\n"):
            result += "\n"
        result += "".join(f"{protected[key].line}\n" for key in sorted(missing))
    return result, updates | missing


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
        core.probe(*core.PROBE_SSH, *ssh_target(target, port), command, input=expected + replacement, binary=True)
        return
    remote = f".ssh/{stage}"
    with tempfile.TemporaryDirectory(prefix="i4-keys-") as tmp:
        path = Path(tmp) / "authorized_keys"
        path.write_text(after)
        try:
            storage_sftp(target, port, f'put "{path}" {remote}\nchmod 600 {remote}\n')
            if live_authorized_keys(name) != before:
                raise core.DeployError("authorized_keys changed since review; refusing to replace it.")
            # SFTP rename must replace atomically or fail. Never unlink the destination first.
            storage_sftp(target, port, f"rename {remote} .ssh/authorized_keys\n")
        except (OSError, core.DeployError, KeyboardInterrupt):
            try:
                storage_sftp(target, port, f"-rm {remote}\n")
            except (OSError, core.DeployError) as error:
                print(f"Could not clean up {target}:{remote}: {error}", file=sys.stderr)
            raise


def authorized_key_report(target, keys, before, entries, missing, protected, updates):
    restricted = {entry.key for entry in entries if entry.options}
    lines = [f"SSH keys on {target}:"]
    for key in sorted(missing):
        state = "missing unrestricted entry" if key in restricted else "missing"
        lines.append(f"  {state}: {key_label(key, keys[key])}")
    for key in sorted(updates):
        lines.append(f"  needs restricted installation: {protected[key].label()}")
    for entry in entries:
        if entry.key in protected:
            state = "protected" if entry.options else "unrestricted service key"
        elif entry.key in keys:
            state = "restricted" if entry.options else "present"
        else:
            state = "extra"
        comment = protected[entry.key].comment if entry.key in protected else keys.get(entry.key, "")
        lines.append(f"  {state}: {entry.label(comment)}")
    noncomment = sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in before.splitlines())
    unparsed = noncomment - len(entries)
    if unparsed:
        lines.append(f"  {unparsed} line(s) not parsed as OpenSSH keys in the current file.")
    return "\n".join(lines)


def missing_authorized_keys(keys, entries):
    return keys.keys() - {entry.key for entry in entries if not entry.options}


def extra_key_entries(keys, protected, entries):
    return [entry for entry in entries if entry.key not in keys and entry.key not in protected]


def review_keys(name, target, keys, *, protected, remove_extra=False):
    before = live_authorized_keys(name)
    entries = list(authorized_key_entries(before))
    missing = missing_authorized_keys(keys, entries)
    _, updates = protected_key_plan(before, protected)
    print(authorized_key_report(target, keys, before, entries, missing, protected, updates), flush=True)
    if remove_extra:
        extra = extra_key_entries(keys, protected, entries)
        approved = [entry.line.rstrip("\r\n") for entry in extra
                    if core.confirm(f"Remove extra key from {target}: {entry.label()}?")]
        return {"extras": [entry.line.rstrip("\r\n") for entry in extra], "remove": approved}
    if any(entry.options and entry.key in missing for entry in entries):
        raise core.DeployError("Refusing to add an unrestricted copy of a key with SSH options.")
    return {"before": core.sha256(before.encode())}


def deploy_keys(name, target, port, keys, review=None, *, protected):
    review = review or review_keys(name, target, keys, protected=protected)
    before = live_authorized_keys(name)
    if core.sha256(before.encode()) != review["before"]:
        raise core.DeployError("authorized_keys changed since review; review a new plan.")
    entries = list(authorized_key_entries(before))
    missing = missing_authorized_keys(keys, entries)
    if any(entry.options and entry.key in missing for entry in entries):
        raise core.DeployError("Refusing to add an unrestricted copy of a key with SSH options.")
    after, updates = protected_key_plan(before, protected)
    if updates:
        replace_authorized_keys(name, target, port, before, after)
    endpoint = ssh_target(target, port)
    if name == "hetzner-keys":
        for key in sorted(missing):
            core.run(*core.STRICT_SSH, *endpoint, "install-ssh-key",
                input=key + "\n", text=True)
    elif missing:
        core.run(*core.STRICT_SSH, *endpoint, ssh_command(ADD_KEYS),
            input="".join(f"{key}\n" for key in sorted(missing)), text=True)
    detail = f"added {len(missing)} main key(s)"
    return f"{detail}, installed {len(updates)} restricted service key(s)" if updates else detail


def remove_extra_keys(name, target, port, keys, review=None, *, protected):
    review = review or review_keys(name, target, keys, protected=protected, remove_extra=True)
    approved = review["remove"]
    if approved:
        before = live_authorized_keys(name)
        entries = list(authorized_key_entries(before))
        _, updates = protected_key_plan(before, protected)
        if missing_authorized_keys(keys, entries) or updates:
            raise core.DeployError("Could not verify the configured keys; no extra keys were removed.")
        # A preceding deploy may have added configured keys. The reviewed extra
        # lines, including any duplicates, must still be exactly the same.
        extra = [entry.line.rstrip("\r\n") for entry in extra_key_entries(keys, protected, entries)]
        if extra != review["extras"]:
            raise core.DeployError("Extra key entries changed since review; no extra keys were removed.")
        remaining = Counter(approved)
        if remaining - Counter(extra):
            raise core.DeployError("Review includes a non-extra key; no extra keys were removed.")
        after = []
        for line in before.splitlines(keepends=True):
            text = line.rstrip("\r\n")
            if remaining[text]:
                remaining[text] -= 1
            else:
                after.append(line)
        replace_authorized_keys(name, target, port, before, "".join(after))
    return f"removed {len(approved)}, kept {len(review['extras']) - len(approved)} extra"


def key_target(name):
    if name == "keenetic-keys":
        if override := os.environ.get("DEPLOY_KEENETIC_SSH"):
            return override, None
        return cfg.KEENETIC, "2222"
    return {
        "bc250-keys": (cfg.BC250, None),
        "hetzner-keys": (cfg.HETZNER, "23"),
    }[name]


def plain_keys(text):
    # Unrestricted OpenSSH keys start with the key type and public blob.
    return {" ".join(line.split()[:2]) for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


def live_authorized_keys(name):
    target, port = key_target(name)
    if name != "hetzner-keys":
        command = ssh_command('file="$HOME/.ssh/authorized_keys"; if [ -e "$file" ]; then cat "$file"; fi')
        return core.probe(*core.PROBE_SSH, *ssh_target(target, port), command, binary=True).stdout.decode()
    with tempfile.TemporaryDirectory(prefix="i4-keys-") as tmp:
        path = Path(tmp) / "authorized_keys"
        storage_sftp(target, port, f'get .ssh/authorized_keys "{path}"\n')
        return path.read_bytes().decode()


def storage_sftp(target, port, commands):
    return core.probe("sftp", "-q", "-b", "-", "-P", port, "-o", "StrictHostKeyChecking=yes",
                      "-o", "ConnectTimeout=5", "--", target, input=commands)


def live_keys(key_job, job, remove_extra, shared=None, *, read_keys=None):
    keys = public_keys(shared=shared)
    protected = protected_keys(key_job, shared=shared)
    before = (live_authorized_keys(key_job) if read_keys is None
              else read_keys("authorized", lambda: live_authorized_keys(key_job)))
    entries = list(authorized_key_entries(before))
    missing = missing_authorized_keys(keys, entries)
    _, updates = protected_key_plan(before, protected)
    if remove_extra:
        extras = len(extra_key_entries(keys, protected, entries))
        detail = f"{extras} extra key(s) available for review" if extras else ""
    else:
        detail = ", ".join(part for part in (
            f"{len(missing)} main key(s) missing" if missing else "",
            f"{len(updates)} service key(s) need restricted installation" if updates else "",
        ) if part)
    if detail:
        print(authorized_key_report(job.desired["destination"], keys, before, entries, missing, protected, updates), flush=True)
        return "pending", detail
    return "deployed", ""
