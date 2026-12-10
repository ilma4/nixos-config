#!/usr/bin/env python3
"""Update Immich from upstream releases. Requires ruamel.yaml."""

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPOSITORY = "immich-app/immich"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases"
VERSION_VARIABLE = "immich-version"
ROOT = Path(__file__).resolve().parent.parent
USAGE = """Usage: update-immich.py [--dry-run|--apply] [--force]

Updates Immich docker-compose image pins and immich-version in immich.nix.
Apply is the default; pass --dry-run to preview changes without writing.
Pass --force to continue even when potential breaking changes are detected."""

BREAKING_KEYWORDS = (
    "breaking change", "breaking:", "migration guide", "manual migration", "manual action",
    "manual step", "manual intervention", "action required", "required action", "requires manual",
    "database migration", "storage template migration", "removed support", "remove support",
    "before upgrading", "after upgrading", "must update", "must be updated", "cannot upgrade",
    "migrating from", "migrate from",
)
NON_BREAKING_PHRASES = (
    "no breaking change", "without breaking changes", "does not contain breaking changes",
    "does not include breaking changes", "nothing is currently planned that requires user intervention",
    "nothing currently planned that requires user intervention",
)
UNSTABLE_LABELS = {
    "alpha", "alfa", "beta", "rc", "preview", "nightly", "dev", "canary", "prerelease",
}


class UpdateError(Exception):
    pass


def parse_arguments(args):
    if "-h" in args or "--help" in args:
        print(USAGE)
        raise SystemExit(0)
    unknown = [arg for arg in args if arg not in ("--apply", "--dry-run", "--force")]
    if unknown:
        raise UpdateError(f"Error: unknown arguments: {' '.join(unknown)}\n{USAGE}")
    if "--apply" in args and "--dry-run" in args:
        raise UpdateError(f"Error: --apply and --dry-run are mutually exclusive\n{USAGE}")
    return "--dry-run" not in args, "--force" in args


def download_text(url):
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "nixos-config-update-tools",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token:
            # Do not forward credentials to the release asset CDN.
            request.add_unredirected_header("Authorization", f"Bearer {token}")
            break
    try:
        with urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8-sig", errors="replace")
    except HTTPError as error:
        raise UpdateError(f"GitHub API/network error: {error.code} {error.reason}") from error
    except (URLError, OSError) as error:
        raise UpdateError(f"GitHub API/network error: {error}") from error


def fetch_json(url):
    text = download_text(url)
    try:
        return json.loads(text)
    except ValueError as error:
        raise UpdateError(f"Error: failed to decode GitHub API response: {error}") from error


def download_compose(version):
    failures = ["Error: all GitHub downloads failed:"]
    for name in ("docker-compose.yml", "docker-compose.yaml"):
        url = f"https://github.com/{REPOSITORY}/releases/download/{version}/{name}"
        try:
            return name, download_text(url)
        except UpdateError as error:
            failures.append(f"- {name} ({url}): {error}")
    raise UpdateError("\n".join(failures))


def nonempty(value):
    return value if value and value.strip() else None


def tag_of(release):
    return nonempty(release.get("tag_name"))


def latest_tag():
    tag = tag_of(fetch_json(f"{RELEASES_URL}/latest"))
    if tag is None:
        raise UpdateError(f"Error: latest GitHub release for {REPOSITORY} has no tag_name")
    return tag


def releases_before(stop_tag):
    releases = []
    page = 1
    while True:
        batch = fetch_json(f"{RELEASES_URL}?per_page=100&page={page}")
        if not batch:
            raise UpdateError(
                f"Error: Release tag {json.dumps(stop_tag)} was not found in GitHub releases for {REPOSITORY}"
            )
        for release in batch:
            if tag_of(release) == stop_tag:
                return releases
            releases.append(release)
        page += 1


def version_key(tag):
    return tuple(map(int, re.findall(r"[0-9]+", tag)))


def unstable(label):
    lower = label.lower()
    return (
        "pre-release" in lower or "pre release" in lower
        or not UNSTABLE_LABELS.isdisjoint(re.split(r"[^a-z0-9]+", lower))
    )


def stable(release):
    return (
        not release.get("draft") and not release.get("prerelease")
        and not any(unstable(release.get(key) or "") for key in ("tag_name", "name"))
    )


def release_date(release):
    published = release.get("published_at")
    return published if published is not None else release.get("created_at")


def changelog(from_tag, to_tag):
    lower, upper = version_key(from_tag), version_key(to_tag)
    if upper <= lower:
        raise UpdateError(
            f"Error: target release {json.dumps(to_tag)} is not newer than current release "
            f"{json.dumps(from_tag)} for {REPOSITORY}"
        )
    releases = releases_before(from_tag)
    if not any(tag_of(release) == to_tag for release in releases):
        raise UpdateError(
            f"Error: Release tag {json.dumps(to_tag)} was not found after "
            f"{json.dumps(from_tag)} in GitHub releases for {REPOSITORY}"
        )
    selected = [
        release for release in releases
        if (tag := tag_of(release)) and lower < version_key(tag) <= upper and stable(release)
    ]
    lines = [
        f"# Releases for `{REPOSITORY}` since `{from_tag}` through `{to_tag}`", "",
        f"Found {len(selected)} stable release(s) newer than `{from_tag}` through `{to_tag}`.", "",
    ]
    for release in sorted(selected, key=lambda release: release_date(release) or ""):
        tag = tag_of(release)
        name = nonempty(release.get("name")) or tag
        date = release_date(release)
        lines.extend([f"## {name}", "", f"- Tag: `{tag}`",
                      f"- Published: `{date if date is not None else 'unknown'}`"])
        if url := nonempty(release.get("html_url")):
            lines.append(f"- URL: {url}")
        lines.extend(["", (release.get("body") or "").strip() or "_No description provided._", ""])
    if not selected:
        lines.extend(["_No newer releases were found._", ""])
    return "\n".join(lines) + "\n"


def gate_breaking_changes(force, release_notes):
    sections = re.split(r"\n(?=[^\S\n]*#)", release_notes.replace("\r\n", "\n"))
    suspicious = []
    for section in sections:
        lower = " ".join(section.lower().split())
        if (not any(phrase in lower for phrase in NON_BREAKING_PHRASES)
                and any(keyword in lower for keyword in BREAKING_KEYWORDS)):
            suspicious.append(section)
    if not suspicious:
        print("\nNo obvious breaking/migration/manual-action sections detected in release notes.")
        return
    print("\nPotential breaking changes or migration/manual-action notes were detected.")
    if force:
        print("Continuing anyway (--force). Review the excerpts below.\n")
    else:
        print("No files were written. Review the excerpts below before applying the update.\n")
    for index, section in enumerate(suspicious[:10], start=1):
        print(f"--- Potential issue {index} ---")
        print("\n".join(section.split("\n")[:80]).strip())
    if len(suspicious) > 10:
        print(f"\n... {len(suspicious) - 10} additional suspicious section(s) omitted.")
    if not force:
        raise SystemExit(1)


def select_assignment(lines):
    pattern = re.compile(r'(\s*)' + re.escape(VERSION_VARIABLE) + r'\s*=\s*"([^"]*)";(.*)')
    matches = [
        (index, *match.groups())
        for index, line in enumerate(lines) if (match := pattern.fullmatch(line))
    ]
    if len(matches) != 1:
        problem = "is not unique" if matches else "was not found"
        raise UpdateError(f'Error: Version variable "{VERSION_VARIABLE}" {problem}')
    return matches[0]


def validate_version(version):
    if not version:
        raise UpdateError("Error: version must not be empty")
    if re.search(r'["\\\n\r]', version):
        raise UpdateError(
            f"Error: version contains characters this script will not quote safely: {json.dumps(version)}"
        )


def parse_yaml(yaml, path, text):
    from ruamel.yaml.error import YAMLError

    try:
        return yaml.load(text)
    except YAMLError as error:
        raise UpdateError(f"Error: failed to parse YAML {path}: {error}") from error


def compose_images(compose):
    services = compose.get("services") if isinstance(compose, dict) else None
    if not isinstance(services, dict):
        return {}
    return {
        name: service["image"] for name, service in services.items()
        if isinstance(service, dict) and isinstance(service.get("image"), str)
    }


def plan_compose_changes(local, upstream):
    if not upstream:
        raise UpdateError("Error: no image entries found in upstream Immich compose file")
    if not local:
        raise UpdateError("Error: no image entries found in local Immich compose file")
    for source, target, images, other in (
        ("upstream", "locally", upstream, local), ("local", "upstream", local, upstream),
    ):
        if missing := images.keys() - other.keys():
            raise UpdateError(
                f"Error: {source} compose contains image services missing {target}: "
                f"{', '.join(sorted(missing))}. Refusing to silently add/remove services; "
                "review Immich compose changes manually."
            )
    return [(name, local[name], upstream[name]) for name in sorted(local)
            if local[name] != upstream[name]]


def updated_compose(yaml, compose, changes):
    from ruamel.yaml.representer import RoundTripRepresenter

    class ComposeRepresenter(RoundTripRepresenter):
        pass

    # Keep explicit nulls when re-emitting the local file.
    ComposeRepresenter.add_representer(
        type(None), lambda self, _: self.represent_scalar("tag:yaml.org,2002:null", "null")
    )
    for name, _, new_image in changes:
        # Use the local scalar style, not the upstream file's formatting.
        compose["services"][name]["image"] = str(new_image)
    yaml.Representer = ComposeRepresenter
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    output = io.StringIO()
    yaml.dump(compose, output)
    return output.getvalue()


def remove_duplicated_env_version(text):
    lines = re.split(r"\r?\n", text)
    updated = [
        "# IMMICH_VERSION is managed by immich-version in immich.nix."
        if line.strip().startswith("IMMICH_VERSION=") else line
        for line in lines
    ]
    return "\n".join(updated) if updated != lines else text


def commit_update(root, from_tag, to_tag, paths):
    message = f"update immich from {from_tag} to {to_tag}"
    print(f"Committing: {message}", flush=True)
    result = subprocess.run(
        ["jj", "commit", "-m", message, *(str(path.relative_to(root)) for path in paths)],
        cwd=root,
    )
    if result.returncode:
        raise UpdateError(f"Error: jj commit failed with exit code {result.returncode}")


def main(args, root=ROOT):
    apply, force = parse_arguments(args)
    try:
        from ruamel.yaml import YAML
    except ModuleNotFoundError as error:
        raise UpdateError("Error: ruamel.yaml is required by update-immich.py") from error

    directory = root / "hosts/nas/docker-services/immich"
    nix, compose, env = (directory / name for name in ("immich.nix", "docker-compose.yml", ".env"))
    for path in (nix, compose, env):
        if not path.is_file():
            raise UpdateError(f"Error: required file does not exist: {path}")

    nix_lines = nix.read_bytes().decode("utf-8").split("\n")
    line, indent, current, trailing = select_assignment(nix_lines)
    latest = latest_tag()
    for version in (current, latest):
        validate_version(version)
    action = "Updated" if apply else "Would update"

    print("\n".join([
        "Service: Immich", f"GitHub repo: {REPOSITORY}", f"Version variable: {VERSION_VARIABLE}",
        f"Nix file: {nix.relative_to(root)}", f"Compose file: {compose.relative_to(root)}",
        f"Current version: {current}", f"Latest release: {latest}",
        f"Mode: {'apply' if apply else 'dry-run'}",
    ]))
    if current != latest:
        release_notes = changelog(current, latest)
        print(f"\nChangelog:\n{release_notes}")
        gate_breaking_changes(force, release_notes)

    asset, upstream_text = download_compose(latest)
    print(f"\nDownloaded upstream {asset} for {latest}.")
    yaml = YAML()
    yaml.preserve_quotes = True
    local_yaml = parse_yaml(yaml, compose, compose.read_text(encoding="utf-8"))
    upstream_yaml = parse_yaml(YAML(typ="safe", pure=True), asset, upstream_text)
    changes = plan_compose_changes(compose_images(local_yaml), compose_images(upstream_yaml))
    if changes:
        print("\nCompose image changes:")
        for name, old_image, new_image in changes:
            print(f"- {name}: {old_image} -> {new_image}")
        print(f"{action} {compose}: {len(changes)} image pin(s)")
    else:
        print(f"{compose}: compose image pins are already aligned with upstream.")

    env_text = env.read_bytes().decode("utf-8")
    updated_env = remove_duplicated_env_version(env_text)
    env_changed = updated_env != env_text
    if env_changed:
        print(f"{action} {env}: remove duplicated IMMICH_VERSION from env file")
    else:
        print(f"{env}: no duplicated IMMICH_VERSION entry found.")

    if apply:
        if changes:
            compose.write_text(updated_compose(yaml, local_yaml, changes), encoding="utf-8")
        if env_changed:
            env.write_text(updated_env, encoding="utf-8")
    if current == latest:
        print(f"{nix}: {VERSION_VARIABLE} is already {latest}")
    else:
        if apply:
            nix_lines[line] = f'{indent}{VERSION_VARIABLE} = "{latest}";{trailing}'
            nix.write_text("\n".join(nix_lines), encoding="utf-8")
        print(f"{action} {nix}: {VERSION_VARIABLE} {current} -> {latest}")

    if apply and (current != latest or changes or env_changed):
        commit_update(root, current, latest, (nix, compose, env))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (UpdateError, OSError, UnicodeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
