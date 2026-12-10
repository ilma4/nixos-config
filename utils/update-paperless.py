#!/usr/bin/env python3
"""Update Paperless container versions from upstream releases. Requires PyYAML."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path("hosts/nas/docker-services/paperless.nix")
PAPERLESS = "paperless-ngx/paperless-ngx"
PAPERLESS_GPT = "icereed/paperless-gpt"
USAGE = "Usage: update-paperless.py [--dry-run|--apply] (default: apply)"
SERVICES = (
    ("broker", "valkey-version", "docker.io/valkey/valkey"),
    ("webserver", "paperless-version", "ghcr.io/paperless-ngx/paperless-ngx"),
    ("tika", "tika-version", "docker.io/apache/tika"),
    ("gotenberg", "gotenberg-version", "docker.io/gotenberg/gotenberg"),
)
ASSIGNMENT = re.compile(r'^(\s*)([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*"([^"]*)";(.*)$')
IMAGE_TAG = re.compile(r"[\w][\w.-]{0,127}", re.ASCII)


def fetch(url, *, error_prefix, headers=None, read_body=True):
    request = Request(url, headers=headers or {})
    if url.startswith("https://api.github.com/"):
        token = next(
            (value for name in ("GITHUB_TOKEN", "GH_TOKEN")
             if (value := os.environ.get(name, "")).strip()),
            None,
        )
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=30) as response:
            return response.read() if read_body else None
    except HTTPError as error:
        error.close()
        raise RuntimeError(f"{error_prefix}: {error.code} {error.reason}") from error
    except OSError as error:
        reason = error.reason if isinstance(error, URLError) else error
        raise RuntimeError(f"{error_prefix}: {reason}") from error


def download_github(url):
    return fetch(
        url,
        error_prefix="GitHub API/network error",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "nixos-config-update-tools",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    ).decode("utf-8-sig", errors="replace")


def latest_tag(repository):
    body = download_github(f"https://api.github.com/repos/{repository}/releases/latest")
    try:
        release = json.loads(body)
    except ValueError as error:
        raise RuntimeError(f"Error: failed to decode GitHub API response: {error}") from error
    tag = field(release, "tag_name")
    if not isinstance(tag, str) or not tag.strip():
        raise RuntimeError(f"Error: latest GitHub release for {repository} has no tag_name")
    return tag


def field(mapping, name):
    return mapping.get(name) if isinstance(mapping, dict) else None


def fetch_upstream():
    import yaml

    with ThreadPoolExecutor(max_workers=2) as pool:
        paperless = pool.submit(latest_tag, PAPERLESS)
        paperless_gpt = pool.submit(latest_tag, PAPERLESS_GPT)
        github_tag, gpt_version = paperless.result(), paperless_gpt.result()
    fetch(
        f"https://hub.docker.com/v2/repositories/{PAPERLESS_GPT}/tags/{quote(gpt_version, safe='')}",
        error_prefix=f"paperless-gpt image tag {gpt_version}",
        read_body=False,
    )
    compose = yaml.safe_load(download_github(
        f"https://raw.githubusercontent.com/{PAPERLESS}/{quote(github_tag, safe='')}"
        "/docker/compose/docker-compose.sqlite-tika.yml"
    ))
    return compose, github_tag, gpt_version


def upstream_versions(compose, github_tag, gpt_version):
    services = field(compose, "services")
    for service, variable, image in SERVICES:
        upstream = field(field(services, service), "image")
        prefix = f"{image}:"
        if not isinstance(upstream, str) or not upstream.startswith(prefix):
            display = "undefined" if upstream is None else upstream
            raise RuntimeError(f"Unexpected upstream image for {service}: {display}")
        version = github_tag.removeprefix("v") if service == "webserver" else upstream[len(prefix):]
        yield variable, version
    yield "paperless-gpt-version", gpt_version


def update_assignments(original, versions):
    lines = original.split("\n")
    assignments = {}
    for index, line in enumerate(lines):
        if match := ASSIGNMENT.fullmatch(line):
            indent, name, value, trailing = match.groups()
            assignments.setdefault(name, []).append((index, indent, value, trailing))

    changes = []
    for name, version in versions:
        if not IMAGE_TAG.fullmatch(version):
            raise RuntimeError(f"Invalid image tag: {version}")
        matches = assignments.get(name, [])
        if len(matches) != 1:
            problem = "is not unique" if matches else "was not found"
            raise RuntimeError(f'Error: Version variable "{name}" {problem}')
        index, indent, value, trailing = matches[0]
        lines[index] = f'{indent}{name} = "{version}";{trailing}'
        print(f"{name}: {value} -> {version}")
        if value != version:
            changes.append(f'{name.removesuffix("-version")}: {value} -> {version}')
    return "\n".join(lines), changes


def main(args):
    if "--help" in args or "-h" in args:
        print(USAGE)
        return
    if set(args) - {"--dry-run", "--apply"} or {"--dry-run", "--apply"}.issubset(args):
        raise RuntimeError(USAGE)
    apply = "--dry-run" not in args
    path = ROOT / CONFIG
    upstream = fetch_upstream()
    original = path.read_bytes().decode("utf-8")
    updated, changes = update_assignments(original, upstream_versions(*upstream))
    if updated == original:
        print("Already up to date.")
        return
    if apply:
        path.write_bytes(updated.encode("utf-8"))
        message = "update paperless services\n\n" + "\n".join(changes)
        print(f"Committing: {message}", flush=True)
        result = subprocess.run(["jj", "commit", "-m", message, str(CONFIG)], cwd=ROOT)
        if result.returncode:
            raise RuntimeError(f"Error: jj commit failed with exit code {result.returncode}")
    print(f"{'Updated' if apply else 'Would update'} {path}")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as error:
        print(error, file=sys.stderr)
        sys.exit(1)
