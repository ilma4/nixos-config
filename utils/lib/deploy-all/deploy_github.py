from dataclasses import dataclass
import json
import os
import shlex
import shutil
import sys
from urllib.request import Request, urlopen

import deploy_cache as storage
import deploy_core as core
import deploy_keys as ssh_keys


GITHUB_HOST = "github.com"
GITHUB_LOGIN = "ilma4"
GITHUB_KEY_SCOPES = "admin:public_key,admin:ssh_signing_key"
GITHUB_KEY_ENDPOINTS = {
    "authentication": "/user/keys",
    "signing": "/user/ssh_signing_keys",
}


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


def github_registered_keys(*, api=None, read_keys=None):
    registered = {}
    for role, endpoint in GITHUB_KEY_ENDPOINTS.items():
        if api is not None:
            pages = json.loads(api(endpoint, "--paginate", "--slurp"))
        elif read_keys is not None:
            pages = read_keys(role, lambda: github_public_key_pages(endpoint))
        else:
            pages = github_public_key_pages(endpoint)
        if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
            raise core.DeployError(f"Unexpected GitHub {role} key list.")
        installed = {}
        for page in pages:
            for entry in page:
                if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
                    raise core.DeployError(f"Unexpected GitHub {role} key entry.")
                keys = ssh_keys.plain_keys(entry["key"])
                if len(keys) != 1:
                    raise core.DeployError(f"Unexpected GitHub {role} key value.")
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
        label = ssh_keys.key_label(key) + "".join(f"  {comment!r}" for comment in dict.fromkeys(filter(None, comments)))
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
        "GH_TEMP_CONFIG_DIR": str(directory),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "0",
        "GIT_CEILING_DIRECTORIES": str(directory.parent),
    }


def github_session_recovery(directory):
    unset = [arg for name in GITHUB_SESSION_UNSET for arg in ("-u", name)]
    settings = [f"{name}={value}" for name, value in github_session_settings(directory).items()]
    logout = shlex.join(("env", *unset, *settings, "gh-temp", "auth", "logout", "--hostname", GITHUB_HOST))
    return (f"Temporary GitHub login may still be active. To revoke it, run:\n"
            f"  cd {shlex.quote(str(directory))} && {logout}\n"
            f"Remove {directory} only after gh-temp confirms revocation.")


def github_keys_for_update(api):
    login = api("/user", "--jq", ".login").strip()
    if login.lower() != GITHUB_LOGIN:
        raise core.DeployError(f"Temporary GitHub login is {login!r}; expected {GITHUB_LOGIN!r}.")
    return github_registered_keys(api=api)


def upload_github_keys(keys, api):
    registered = github_keys_for_update(api)
    missing = {role: keys.keys() - installed.keys() for role, installed in registered.items()}
    for role, endpoint in GITHUB_KEY_ENDPOINTS.items():
        for key in sorted(missing[role]):
            title = f"nixos-config {core.sha256(key.encode())[:12]}"
            api(endpoint, "--method", "POST", "--silent",
                "--raw-field", f"title={title}", "--raw-field", f"key={key}")
        if missing[role]:
            print(f"github-keys: added {len(missing[role])} {role} key(s).", flush=True)
    return "added " + ", ".join(f"{len(absent)} {role}" for role, absent in missing.items())


def remove_github_keys(keys, api, approved):
    registered = github_keys_for_update(api)
    if any(not keys.keys() <= installed.keys() for installed in registered.values()):
        raise core.DeployError("Could not verify the configured GitHub keys; no extra keys were removed.")
    extras = sum(len(installed.keys() - keys.keys()) for installed in registered.values())
    removed = 0
    for role, key, key_id in approved:
        entry = registered[role].get(key)
        label = ssh_keys.key_label(key, entry.comment if entry else "")
        if entry is None or entry.id != key_id:
            print(f"github-keys: {role} key changed since review; left alone: {label}",
                  flush=True)
            continue
        api(f"{GITHUB_KEY_ENDPOINTS[role]}/{key_id}", "--method", "DELETE", "--silent")
        removed += 1
        print(f"github-keys: removed {role} key {label}.", flush=True)
    return f"removed {removed}, kept {extras - removed} extra"


def review_github_keys(keys, *, remove_extra=False):
    directory = (storage.cache_file().parent / "github-auth").resolve()
    if directory.exists():
        raise core.DeployError(github_session_recovery(directory))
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
            label = ssh_keys.key_label(key, installed[key].comment)
            if type(key_id) is not int or key_id <= 0:
                print(f"Cannot safely identify extra {role} key {label}; leaving it alone.", flush=True)
            elif core.confirm(f"Remove extra GitHub {role} key {label}?"):
                approved.append((role, key, key_id))
    return {"approved": approved, "kept": extras - len(approved)}


def deploy_github_keys(keys, review=None, *, remove_extra=False):
    review = review or review_github_keys(keys, remove_extra=remove_extra)
    directory = (storage.cache_file().parent / "github-auth").resolve()
    if remove_extra:
        if not review["approved"]:
            return f"removed 0, kept {review['kept']} extra"
    elif review["complete"]:
        print("All configured keys are registered; no GitHub login needed.", flush=True)
        return "all configured keys registered"
    if not sys.stdin.isatty():
        raise core.DeployError("Run this GitHub key target in a terminal to approve the one-time login.")
    if not shutil.which("gh-temp"):
        raise core.DeployError("gh-temp is required to manage GitHub SSH keys.")

    directory.mkdir(mode=0o700)
    env = {name: value for name, value in os.environ.items() if name not in GITHUB_SESSION_UNSET}
    env.update(github_session_settings(directory))

    def api(endpoint, *args):
        return core.probe("gh-temp", "api", "--hostname", GITHUB_HOST, endpoint, *args,
                          cwd=directory, env=env).stdout

    try:
        help_text = core.probe("gh-temp", "auth", "logout", "--help", cwd=directory, env=env).stdout
        if "--no-revoke" not in help_text:
            raise core.DeployError("Upgrade gh-temp to a version that revokes OAuth tokens on logout.")
        print(f"Approve the one-time GitHub login for {GITHUB_LOGIN}; it will be revoked after the key changes.",
              flush=True)
        core.run("gh-temp", "auth", "login", "--hostname", GITHUB_HOST, "--web", "--expiring",
                 "--git-protocol", "ssh", "--skip-ssh-key",
                 "--scopes", GITHUB_KEY_SCOPES, cwd=directory, env=env)
        if remove_extra:
            return remove_github_keys(keys, api, review["approved"])
        return upload_github_keys(keys, api)
    finally:
        # A failed or interrupted login can still have persisted its token.
        if (directory / "hosts.yml").exists():
            try:
                logout = core.probe("gh-temp", "auth", "logout", "--hostname", GITHUB_HOST,
                                    timeout=45, cwd=directory, env=env)
                if "Revoked GitHub CLI OAuth token" not in logout.stderr:
                    raise core.DeployError("gh-temp did not confirm token revocation.")
                print("Revoked the temporary GitHub login.", flush=True)
            except (core.DeployError, OSError, KeyboardInterrupt) as error:
                raise core.DeployError(f"{error}\n{github_session_recovery(directory)}") from error
        shutil.rmtree(directory)


def live_github_keys(remove_extra, shared=None, *, read_keys=None):
    keys = ssh_keys.public_keys("github-pub-keys", shared=shared)
    registered = github_registered_keys(read_keys=read_keys)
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
