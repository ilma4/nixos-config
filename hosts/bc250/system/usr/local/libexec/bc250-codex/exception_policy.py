"""Explicit accepted-risk baselines; never match names or versions alone."""
import json
from pathlib import Path
import re
import stat

POLICY = Path("/etc/package-review/exceptions.json")


def notify_skipped(entry, prefix):
    findings = entry.get("accepted_findings", [])
    noun = "warning" if len(findings) == 1 else "warnings"
    print(f"{prefix} Review skipped under accepted exception {entry['id']}: "
          f"{entry['package']} {entry['version']} ({len(findings)} accepted {noun})", flush=True)
    for finding in findings:
        print(f"{prefix} WARNING [{finding['severity'].upper()}] (accepted risk): "
              f"{finding['file']}: {finding['detail']}", flush=True)
    if findings:
        print(f"{prefix} These risks remain present; the exception permits installation.", flush=True)
    if entry.get("review_report"):
        print(f"{prefix} Review report: {entry['review_report']}", flush=True)


def load():
    if not POLICY.exists():
        return []
    metadata = POLICY.lstat()
    parent = POLICY.parent.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022
            or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022):
        raise RuntimeError("exception policy must be a root-owned, non-writable regular file")
    if metadata.st_size > 2 * 1024 * 1024:
        raise RuntimeError("exception policy exceeds size limit")
    policy = json.loads(POLICY.read_text())
    if policy.get("format_version") != 1 or not isinstance(policy.get("exceptions"), list):
        raise RuntimeError("invalid exception policy format")
    entries = policy["exceptions"]
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get("kind") not in ("aur", "bc250")
                or not isinstance(entry.get("id"), str) or not entry["id"]
                or not isinstance(entry.get("package"), str)
                or not isinstance(entry.get("version"), str)
                or not entry.get("accepted_findings") or not entry.get("rationale")):
            raise RuntimeError("invalid exception entry")
        hashes = ("source_digest", "pkgbuild_sha256") if entry["kind"] == "aur" else ("archive_sha256", "pkgbuild_sha256")
        if any(not re.fullmatch(r"[0-9a-f]{64}", entry.get(key, "")) for key in hashes):
            raise RuntimeError("invalid exception fingerprint")
    return entries


def match_aur(source_digest, pkgbuild_sha256, entries=None):
    for entry in load() if entries is None else entries:
        if (entry["kind"] == "aur" and entry["source_digest"] == source_digest
                and entry["pkgbuild_sha256"] == pkgbuild_sha256):
            return entry
    return None


def match_bc250(package, entries=None):
    for entry in load() if entries is None else entries:
        if (entry["kind"] == "bc250" and package.get("repo") == "bc250-cachyos"
                and entry["package"] == package.get("name") and entry["version"] == package.get("version")
                and entry["archive_sha256"] == package.get("sha256")):
            return entry
    return None
