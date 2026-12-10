"""GitHub release lookups, downloads, and changelogs for service updates."""

import json
import os
import re
from urllib.request import Request

from http_client import fetch


_API_URL = "https://api.github.com/"
_UNSTABLE_LABELS = {
    "alpha", "alfa", "beta", "rc", "preview", "nightly", "dev", "canary", "prerelease",
}


def download_text(url):
    is_api = url.startswith(_API_URL)
    headers = {"User-Agent": "nixos-config-update-tools"}
    if is_api:
        headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
    request = Request(url, headers=headers)
    if is_api:
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            if token := os.environ.get(name, "").strip():
                # Never forward credentials to a redirect destination.
                request.add_unredirected_header("Authorization", f"Bearer {token}")
                break
    return fetch(request, error_prefix="GitHub API/network error").decode(
        "utf-8-sig", errors="replace"
    )


def download_first_text(downloads):
    failures = ["Error: all GitHub downloads failed:"]
    for label, url in downloads:
        try:
            return label, download_text(url)
        except RuntimeError as error:
            failures.append(f"- {label} ({url}): {error}")
    raise RuntimeError("\n".join(failures))


def _fetch_json(url):
    text = download_text(url)
    try:
        return json.loads(text)
    except ValueError as error:
        raise RuntimeError(f"Error: failed to decode GitHub API response: {error}") from error


def _nonempty(value):
    return value if isinstance(value, str) and value.strip() else None


def _tag_of(release):
    return _nonempty(release.get("tag_name")) if isinstance(release, dict) else None


def latest_tag(repository):
    tag = _tag_of(_fetch_json(f"{_API_URL}repos/{repository}/releases/latest"))
    if tag is None:
        raise RuntimeError(f"Error: latest GitHub release for {repository} has no tag_name")
    return tag


def _releases_before(repository, stop_tag):
    releases = []
    page = 1
    while True:
        batch = _fetch_json(f"{_API_URL}repos/{repository}/releases?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise RuntimeError(f"Error: expected a GitHub release list for {repository}")
        if not batch:
            raise RuntimeError(
                f"Error: Release tag {json.dumps(stop_tag)} was not found in GitHub releases for {repository}"
            )
        for release in batch:
            if _tag_of(release) == stop_tag:
                return releases
            releases.append(release)
        page += 1


def _version_key(tag):
    return tuple(map(int, re.findall(r"[0-9]+", tag)))


def _unstable(label):
    lower = label.lower()
    return (
        "pre-release" in lower or "pre release" in lower
        or not _UNSTABLE_LABELS.isdisjoint(re.split(r"[^a-z0-9]+", lower))
    )


def _stable(release):
    return (
        not release.get("draft") and not release.get("prerelease")
        and not any(_unstable(_nonempty(release.get(key)) or "") for key in ("tag_name", "name"))
    )


def _release_date(release):
    published = release.get("published_at")
    return published if published is not None else release.get("created_at")


def changelog(repository, from_tag, to_tag):
    selected = []
    if from_tag != to_tag:
        lower, upper = _version_key(from_tag), _version_key(to_tag)
        if upper <= lower:
            raise RuntimeError(
                f"Error: target release {json.dumps(to_tag)} is not newer than current release "
                f"{json.dumps(from_tag)} for {repository}"
            )
        releases = _releases_before(repository, from_tag)
        if not any(_tag_of(release) == to_tag for release in releases):
            raise RuntimeError(
                f"Error: Release tag {json.dumps(to_tag)} was not found after "
                f"{json.dumps(from_tag)} in GitHub releases for {repository}"
            )
        selected = [
            release for release in releases
            if (tag := _tag_of(release)) and lower < _version_key(tag) <= upper and _stable(release)
        ]
    lines = [
        f"# Releases for `{repository}` since `{from_tag}` through `{to_tag}`", "",
        f"Found {len(selected)} stable release(s) newer than `{from_tag}` through `{to_tag}`.", "",
    ]
    for release in sorted(selected, key=lambda release: _release_date(release) or ""):
        tag = _tag_of(release)
        name = _nonempty(release.get("name")) or tag
        date = _release_date(release)
        lines.extend([f"## {name}", "", f"- Tag: `{tag}`",
                      f"- Published: `{date if date is not None else 'unknown'}`"])
        if url := _nonempty(release.get("html_url")):
            lines.append(f"- URL: {url}")
        body = _nonempty(release.get("body"))
        lines.extend(["", body.strip() if body else "_No description provided._", ""])
    if not selected:
        lines.extend(["_No newer releases were found._", ""])
    return "\n".join(lines) + "\n"
