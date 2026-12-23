import shlex
from uuid import uuid4

import deploy_config as cfg
import deploy_core as core
import deploy_keys as ssh_keys


def ssh_target():
    return ("-p", cfg.KINDLE_PORT, "--", cfg.KINDLE)


def ssh_command(script):
    return shlex.join(("sh", "-c", script))


def foot_terminfo_source():
    # The local entry is compiled for ncurses 6.6 (extended-number magic),
    # which the Kindle's ncurses 5.6 cannot read. Exporting it as source
    # lets the Kindle's own tic rebuild an old-format entry instead.
    try:
        raw = core.output("infocmp", "-1", "foot")
    except core.COMMAND_ERRORS as error:
        raise core.DeployError(f"Could not obtain the local foot terminfo source via infocmp: {error}") from error
    source = "\n".join(line for line in raw.splitlines() if not line.startswith("#")) + "\n"
    if not source.startswith("foot|"):
        raise core.DeployError("Local infocmp output does not describe a foot terminfo entry.")
    return source


ADD_KEYS = r"""
set -eu
dir="/mnt/us/koreader/settings/SSH"
file="$dir/authorized_keys"
mkdir -p "$dir"
touch "$file"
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
    printf '\n%s' "$pending" >> "$file"
fi
"""


def live_authorized_keys():
    command = ssh_command(
        f'file={shlex.quote(cfg.KINDLE_SSH_DIR + "/authorized_keys")}; '
        'if [ -e "$file" ]; then cat "$file"; fi'
    )
    return core.probe(*core.PROBE_SSH, *ssh_target(), command, binary=True).stdout.decode()


def deploy_kindle_keys(keys):
    before = live_authorized_keys()
    missing = sorted(ssh_keys.missing_authorized_keys(keys, list(ssh_keys.authorized_key_entries(before))))
    if missing:
        core.run(*core.STRICT_SSH, *ssh_target(), ssh_command(ADD_KEYS),
                 input="".join(f"{key}\n" for key in missing), text=True)
    return len(missing)


# Compile the source with the Kindle's tic into a private /tmp directory and
# report whether that matches the installed entry. /tmp is tmpfs, so a live
# check never touches the persistent filesystems.
TERMINFO_MATCH = r"""
set -eu
stage="/tmp/$stage"
mkdir -p "$stage"
cat > "$stage/foot.src"
tic -o "$stage/ti" "$stage/foot.src"
expected=$(sha256sum "$stage/ti/f/foot" | cut -d' ' -f1)
if [ -f /usr/share/terminfo/f/foot ]; then
    actual=$(sha256sum /usr/share/terminfo/f/foot | cut -d' ' -f1)
else
    actual=missing
fi
rm -rf -- "$stage"
printf 'expected %s\nactual %s\n' "$expected" "$actual"
"""


def terminfo_matches(source):
    stage = ".i4-kindles-" + uuid4().hex
    command = ssh_command(f"stage={shlex.quote(stage)}\n" + TERMINFO_MATCH)
    output = core.probe(*core.PROBE_SSH, *ssh_target(), command, input=source).stdout
    values = {}
    for line in output.splitlines():
        name, _, value = line.partition(" ")
        if name in ("expected", "actual") and value:
            values[name] = value
    if set(values) != {"expected", "actual"}:
        raise core.DeployError(f"Unexpected terminfo check output from Kindle: {output.strip()!r}")
    return values["actual"] != "missing" and values["expected"] == values["actual"]


INSTALL_TERMINFO = r"""
set -eu
stage="/tmp/$stage"
mkdir -p "$stage"
cat > "$stage/foot.src"
trap 'mount -o remount,ro / 2>/dev/null || true; rm -rf -- "$stage"' EXIT
mount -o remount,rw /
mkdir -p /usr/share/terminfo/f
tic -o /usr/share/terminfo "$stage/foot.src"
chmod 644 /usr/share/terminfo/f/foot
mount -o remount,ro /
env -u TERMINFO -u TERMINFO_DIRS TERM=foot infocmp foot >/dev/null
"""


def deploy_kindle_terminfo(source):
    stage = ".i4-kindles-" + uuid4().hex
    command = ssh_command(f"stage={shlex.quote(stage)}\n" + INSTALL_TERMINFO)
    core.run(*core.STRICT_SSH, *ssh_target(), command, input=source, text=True)


def live_kindle(keys, source):
    before = live_authorized_keys()
    missing = ssh_keys.missing_authorized_keys(keys, list(ssh_keys.authorized_key_entries(before)))
    pending = []
    if missing:
        print(f"SSH keys missing from {cfg.KINDLE_SSH_DIR}/authorized_keys:", flush=True)
        for key in sorted(missing):
            print(f"  missing: {ssh_keys.key_label(key, keys[key])}", flush=True)
        pending.append(f"{len(missing)} SSH key(s) missing from KOReader")
    if not terminfo_matches(source):
        pending.append("foot terminfo missing or differs from the local entry")
    if pending:
        return "pending", "; ".join(pending)
    return "deployed", ""


def deploy_kindle(keys, source):
    added = deploy_kindle_keys(keys)
    deploy_kindle_terminfo(source)
    return f"added {added} SSH key(s) to KOReader, installed foot terminfo"
