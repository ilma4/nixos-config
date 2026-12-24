from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

import deploy_config as cfg
import deploy_core as core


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
        raise core.DeployError(f"Invalid deployment cache: {path}")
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
        and check.get("state") in ("deployed", "pending", "reported", *cfg.STATUS_ERRORS)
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


def recent_tailscale_check(check, entry):
    try:
        checked_at = datetime.fromisoformat(check["checked_at"])
    except ValueError:
        return None
    if checked_at.tzinfo is None:
        return None
    age = datetime.now(timezone.utc) - checked_at
    if timedelta(0) <= age < cfg.TAILSCALE_STATUS_TTL:
        return dict(check, last=entry.get("deployed_at", "never recorded"), cached=True)
    return None


def recovery_release_cache_file(path=None):
    return (cache_file() if path is None else path).parent / "recovery-releases.json"


def load_recovery_release(revision, path=None):
    if not cfg.REV_RE.fullmatch(revision):
        return None
    target = recovery_release_cache_file(path)
    try:
        data = json.loads(target.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    release = data.get(revision)
    return release if isinstance(release, str) and re.fullmatch(r"\d{2}\.\d{2}", release) else None


def save_recovery_release(revision, release, path=None):
    if not cfg.REV_RE.fullmatch(revision) or not re.fullmatch(r"\d{2}\.\d{2}", release):
        return
    target = recovery_release_cache_file(path)
    try:
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (target.parent / "cache.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = json.loads(target.read_text())
            except (OSError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            data.pop(revision, None)
            data[revision] = release
            while len(data) > 32:
                data.pop(next(iter(data)))
            write_cache(target, data)
    except OSError:
        # Optional optimization cache must not fail read-only status checks.
        return
