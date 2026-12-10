#!/usr/bin/env python3
"""Update Immich from upstream releases. Requires ruamel.yaml."""

import io
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

import github
from nix_value import assignments, select_assignment, validate_value

REPOSITORY = "immich-app/immich"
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


class UpdateError(RuntimeError):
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
    assignment = select_assignment(VERSION_VARIABLE, assignments(nix_lines))
    current = assignment.value
    validate_value(current)
    latest = github.latest_tag(REPOSITORY)
    updated_line = assignment.line_with_value(latest)
    action = "Updated" if apply else "Would update"

    print("\n".join([
        "Service: Immich", f"GitHub repo: {REPOSITORY}", f"Version variable: {VERSION_VARIABLE}",
        f"Nix file: {nix.relative_to(root)}", f"Compose file: {compose.relative_to(root)}",
        f"Current version: {current}", f"Latest release: {latest}",
        f"Mode: {'apply' if apply else 'dry-run'}",
    ]))
    if current != latest:
        release_notes = github.changelog(REPOSITORY, current, latest)
        print(f"\nChangelog:\n{release_notes}")
        gate_breaking_changes(force, release_notes)

    assets_url = f"https://github.com/{REPOSITORY}/releases/download/{quote(latest, safe='')}"
    asset, upstream_text = github.download_first_text(
        (name, f"{assets_url}/{name}") for name in ("docker-compose.yml", "docker-compose.yaml")
    )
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
            nix_lines[assignment.index] = updated_line
            nix.write_text("\n".join(nix_lines), encoding="utf-8")
        print(f"{action} {nix}: {VERSION_VARIABLE} {current} -> {latest}")

    if apply and (current != latest or changes or env_changed):
        commit_update(root, current, latest, (nix, compose, env))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (RuntimeError, OSError, UnicodeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
