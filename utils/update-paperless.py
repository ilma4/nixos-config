#!/usr/bin/env python3
"""Update Paperless container versions from upstream releases. Requires PyYAML."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote
from urllib.request import Request

import github
from http_client import fetch
from nix_value import assignments, select_assignment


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
IMAGE_TAG = re.compile(r"[\w][\w.-]{0,127}", re.ASCII)


def field(mapping, name):
    return mapping.get(name) if isinstance(mapping, dict) else None


def fetch_upstream():
    import yaml

    with ThreadPoolExecutor(max_workers=2) as pool:
        paperless = pool.submit(github.latest_tag, PAPERLESS)
        paperless_gpt = pool.submit(github.latest_tag, PAPERLESS_GPT)
        github_tag, gpt_version = paperless.result(), paperless_gpt.result()
    fetch(
        Request(f"https://hub.docker.com/v2/repositories/{PAPERLESS_GPT}/tags/{quote(gpt_version, safe='')}"),
        error_prefix=f"paperless-gpt image tag {gpt_version}",
        read_body=False,
    )
    compose = yaml.safe_load(github.download_text(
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
    parsed = assignments(lines)

    changes = []
    for name, version in versions:
        if not IMAGE_TAG.fullmatch(version):
            raise RuntimeError(f"Invalid image tag: {version}")
        assignment = select_assignment(name, parsed)
        value = assignment.value
        lines[assignment.index] = assignment.line_with_value(version)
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
