import json
import shlex
from uuid import uuid4

import deploy_config as cfg
import deploy_core as core
import deploy_keys as ssh_keys

# KOReader RSS feeds deployed to /mnt/us/books/RSS/feed_config.lua.
# Add a feed by appending one dict here, then run: utils/deploy-all.py kindle
# Fields mirror the Lua table KOReader's newsdownloader reads:
#   url, limit, download_full_article, include_images, enable_filter,
#   filter_element (CSS selector for the article body when filtering),
#   block_element (CSS selector to remove), http_auth ({username, password}).
RSS_FEEDS = [
    {
        "url": "https://github.com/koreader/koreader/releases.atom",
        "limit": 3,
        "download_full_article": False,
        "include_images": False,
        "enable_filter": True,
        "filter_element": "div.release-main-section",
    },
    {
        "url": "https://rssalchemy.efprojects.com",
        "limit": 5,
        "download_full_article": False,
        "include_images": True,
        "enable_filter": False,
        "filter_element": "",
    },
    {
        "url": "https://rsshub.ilma4.home.arpa/hackernews",
        "limit": 10,
        "download_full_article": False,
        "include_images": False,
        "enable_filter": False,
        "filter_element": "",
    },
    {
        "url": "https://meduza.io/rss/all",
        "limit": 10,
        "download_full_article": False,
        "include_images": True,
        "enable_filter": False,
        "filter_element": "",
    },
]

RSS_CONFIG = "/mnt/us/books/RSS/feed_config.lua"


def _lua_bool(value):
    return "true" if value else "false"


def _lua_http_auth(auth):
    if not auth:
        return "{}"
    if not all(isinstance(value, str) for value in auth.values()):
        raise core.DeployError(f"http_auth values must be strings, got: {auth!r}")
    return "{ " + ", ".join(f"{key} = {json.dumps(value)}" for key, value in auth.items()) + " }"


def rss_config_text(feeds=RSS_FEEDS):
    entries = []
    for feed in feeds:
        entries.append("  {\n"
                       f"    [1] = {json.dumps(feed['url'])},\n"
                       f"    limit = {feed['limit']},\n"
                       f"    download_full_article = {_lua_bool(feed['download_full_article'])},\n"
                       f"    include_images = {_lua_bool(feed['include_images'])},\n"
                       f"    enable_filter = {_lua_bool(feed['enable_filter'])},\n"
                       f"    filter_element = {json.dumps(feed.get('filter_element', ''))},\n"
                       f"    block_element = {json.dumps(feed.get('block_element', ''))},\n"
                       f"    http_auth = {_lua_http_auth(feed.get('http_auth', {}))},\n"
                       "  },")
    return "return {\n" + "\n".join(entries) + "\n}\n"


def ssh_target():
    return ("-p", cfg.KINDLE_PORT, "--", cfg.KINDLE)


def ssh_command(script):
    return shlex.join(("sh", "-c", script))


def foot_terminfo_source(shared=None):
    return core.cached(shared, ("foot_terminfo",), _foot_terminfo_source)


def _foot_terminfo_source():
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

RSS_SHA256 = r"""
set -eu
if [ -f "$config" ]; then
    sha256sum "$config" | cut -d' ' -f1
else
    echo missing
fi
"""


def live_rss_sha256():
    command = ssh_command(f"config={shlex.quote(RSS_CONFIG)}\n" + RSS_SHA256)
    return core.probe(*core.PROBE_SSH, *ssh_target(), command).stdout.strip()


def rss_matches(text):
    return live_rss_sha256() == core.sha256(text.encode())


INSTALL_RSS = r"""
set -eu
stage="/tmp/$stage"
cat > "$stage"
trap 'rm -f -- "$stage"' EXIT
mkdir -p /mnt/us/books/RSS
mv "$stage" "$config"
chmod 644 "$config"
"""


def deploy_kindle_rss(text):
    if rss_matches(text):
        return False
    stage = ".i4-kindles-rss-" + uuid4().hex
    command = ssh_command(f"stage={shlex.quote(stage)}\nconfig={shlex.quote(RSS_CONFIG)}\n" + INSTALL_RSS)
    core.run(*core.STRICT_SSH, *ssh_target(), command, input=text, text=True)
    return True


def live_kindle(keys, source, rss_text):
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
    if not rss_matches(rss_text):
        pending.append("RSS feed config missing or differs from the deployment script")
    if pending:
        return "pending", "; ".join(pending)
    return "deployed", ""


def deploy_kindle(keys, source, rss_text):
    added = deploy_kindle_keys(keys)
    deploy_kindle_terminfo(source)
    rss_updated = deploy_kindle_rss(rss_text)
    return (f"added {added} SSH key(s) to KOReader, installed foot terminfo, "
            f"{'updated' if rss_updated else 'RSS feeds already up to date'}")
