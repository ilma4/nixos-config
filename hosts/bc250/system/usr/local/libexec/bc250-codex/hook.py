#!/usr/bin/python3
"""Read-only evidence collection for the bc250-cachyos pre-transaction hook."""
from collections import Counter
from compression import zstd
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat
import subprocess
import sys
import tarfile
import time
import urllib.request
from exception_policy import match_bc250, notify_skipped

REPO = "bc250-cachyos"
GITHUB = "MastaG/linux-cachyos-bc250"
API = "https://api.github.com/repos/" + GITHUB
MAX_TEXT = 2 * 1024 * 1024
MAX_EVIDENCE = 32 * 1024 * 1024
SESSION = "/usr/local/libexec/bc250-codex/session.py"


def get(url, limit=MAX_TEXT):
    request = urllib.request.Request(url, headers={"User-Agent": "bc250-codex-security-hook"})
    with urllib.request.urlopen(request, timeout=45) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise RuntimeError("source exceeds size limit: " + url)
    return body


def fields(text):
    result = {}
    for line in text.splitlines():
        if " = " in line and not line.lstrip().startswith("#"):
            key, value = line.strip().split(" = ", 1)
            result.setdefault(key, []).append(value)
    return result


def one(data, key):
    values = data.get(key, [])
    if len(values) != 1:
        raise RuntimeError("missing/ambiguous metadata: " + key)
    return values[0]


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_path(name):
    while name.startswith("./"):
        name = name[2:]
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise RuntimeError("unsafe archive path: " + name)
    return name


def archive_evidence(path, expected):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("package archive is not a regular file")
    if sha256(path) != expected["sha256"]:
        raise RuntimeError("archive does not match selected repository checksum")
    control_prefixes = ("etc/", "usr/lib/systemd/", "usr/share/libalpm/", "usr/lib/udev/",
                        "usr/lib/tmpfiles.d/", "usr/lib/sysusers.d/", "usr/share/applications/",
                        "usr/share/glvnd/", "usr/share/drirc.d/", "usr/share/vulkan/",
                        "usr/lib/environment.d/", "usr/lib/modules-load.d/", "usr/lib/modprobe.d/")
    metadata, contents, notable = {}, [], []
    counts = Counter()
    total = count = 0
    with zstd.open(path, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            count += 1
            if count > 500000 or member.size > 16 * 1024**3:
                raise RuntimeError("archive exceeds inventory limits")
            name = safe_path(member.name)
            if member.ischr() or member.isblk() or member.isfifo():
                raise RuntimeError("device/FIFO in package: " + name)
            executable = bool(member.mode & 0o111) and member.isfile()
            control = (name.startswith(control_prefixes) or name in (".PKGINFO", ".BUILDINFO", ".INSTALL")
                       or (name.startswith("usr/share/steam/compatibilitytools.d/")
                           and name.endswith((".json", ".vdf", ".config")))
                       or (name.startswith("usr/lib/modules/") and "/build/" in name
                           and (PurePosixPath(name).name.startswith("Makefile")
                                or ("/scripts/" in name and name.endswith((".py", ".sh", ".pl", ".awk", ".mk")))))
                       or name.endswith("/protonfixes/upscalers.py")
                       or name.endswith((".conf", ".rules")))
            privileged = bool(member.mode & 0o6000 or member.mode & 0o002)
            counts["/".join(PurePosixPath(name).parts[:3])] += 1
            if executable or control or privileged or member.issym() or member.islnk():
                notable.append({"path": name, "mode": oct(member.mode), "uid": member.uid,
                                "gid": member.gid, "size": member.size,
                                "type": member.type.decode("ascii", errors="replace"),
                                "link": member.linkname})
            if not member.isfile():
                continue
            file = archive.extractfile(member)
            head = file.read(min(512, member.size))
            binary = head.startswith((b"\x7fELF", b"MZ")) or b"\0" in head
            # Include root/control inputs and executable/interpreter scripts.
            if not control and (binary or not (executable or head.startswith(b"#!"))):
                continue
            if binary:
                if name in (".PKGINFO", ".BUILDINFO", ".INSTALL"):
                    raise RuntimeError("binary package metadata/scriptlet")
                continue
            if member.size > MAX_TEXT:
                raise RuntimeError("script/control file exceeds review limit: " + name)
            body = head + file.read(MAX_TEXT + 1 - len(head))
            total += len(body)
            if total > 3 * 1024 * 1024:
                raise RuntimeError("package script evidence exceeds review limit")
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                if control or head.startswith(b"#!"):
                    raise RuntimeError("cannot decode script/control file: " + name)
                continue
            contents.append({"path": name, "contents": text,
                             "sha256": hashlib.sha256(body).hexdigest()})
            if name in (".PKGINFO", ".BUILDINFO"):
                if name in metadata:
                    raise RuntimeError("duplicate archive metadata")
                metadata[name] = fields(text)
    info = metadata.get(".PKGINFO", {})
    build = metadata.get(".BUILDINFO", {})
    if one(info, "pkgname") != expected["name"] or one(info, "pkgver") != expected["version"]:
        raise RuntimeError("archive package name/version mismatch")
    recipe_hash = one(build, "pkgbuild_sha256sum")
    if not re.fullmatch(r"[0-9a-f]{64}", recipe_hash):
        raise RuntimeError("invalid PKGBUILD hash in .BUILDINFO")
    return {"package": expected, "pkgbase": one(info, "pkgbase"), "pkgbuild_sha256": recipe_hash,
            "files": contents, "inventory": notable, "directory_counts": dict(counts),
            "total_archive_entries": count, "binary_review": "inventory only"}


class Sources:
    def __init__(self):
        release = json.loads(get(API + "/releases/tags/repo", 2 * 1024 * 1024))
        self.assets = {asset["name"]: asset["browser_download_url"] for asset in release["assets"]}
        self.cache = {}
        self.recipes = {}
        self.tree = None
        self.revision = None
        for name in self.assets:
            if name.endswith("-PKGBUILD"):
                body = self.asset(name)
                self.recipes[hashlib.sha256(body).hexdigest()] = name

    def asset(self, name):
        if name not in self.cache:
            url = self.assets[name]
            if not url.startswith("https://github.com/" + GITHUB + "/releases/download/"):
                raise RuntimeError("unexpected packaging asset URL")
            self.cache[name] = get(url)
        return self.cache[name]

    def repository_file(self, basename, pkgbase):
        if self.tree is None:
            env = self.asset("build-info.env").decode()
            match = re.search(r"^GITHUB_SHA=([0-9a-f]{40})$", env, re.M)
            if not match:
                raise RuntimeError("missing packaging source revision")
            self.revision = match[1]
            tree = json.loads(get(API + "/git/trees/" + self.revision + "?recursive=1", 4 * 1024 * 1024))
            if tree.get("truncated"):
                raise RuntimeError("packaging source tree is truncated")
            self.tree = [item["path"] for item in tree["tree"] if item["type"] == "blob"]
        candidates = [path for path in self.tree if path == "packages/" + pkgbase + "/" + basename]
        if not candidates:
            candidates = [path for path in self.tree if path.endswith("/" + basename)]
        if len(candidates) > 1:
            # GE-Proton and CachyOS Proton deliberately publish distinct
            # patches with the same basename in their common source tree.
            family = ("ge-proton" if pkgbase.startswith("protonge-") else
                      "proton-cachyos" if pkgbase.startswith("proton-cachyos-") else None)
            if family:
                candidates = [path for path in candidates if "/patches/" + family + "/" in path]
        if len(candidates) != 1:
            raise RuntimeError("cannot locate local packaging source: " + basename)
        path = candidates[0]
        key = "git:" + path
        if key not in self.cache:
            self.cache[key] = get("https://raw.githubusercontent.com/" + GITHUB + "/" + self.revision + "/" + path)
        return self.cache[key]

    def for_package(self, package):
        digest = package["pkgbuild_sha256"]
        name = self.recipes.get(digest)
        if not name:
            raise RuntimeError("no published PKGBUILD matches .BUILDINFO for " + package["package"]["name"])
        prefix = name.removesuffix("-PKGBUILD")
        srcinfo_name = prefix + ".SRCINFO"
        if srcinfo_name not in self.assets:
            raise RuntimeError("missing published .SRCINFO: " + prefix)
        srcinfo = self.asset(srcinfo_name).decode("utf-8")
        parsed = fields(srcinfo)
        epoch = parsed.get("epoch", ["0"])[0]
        version = (epoch + ":" if epoch != "0" else "") + one(parsed, "pkgver") + "-" + one(parsed, "pkgrel")
        expected = package["package"]
        if version != expected["version"] or expected["name"] not in parsed.get("pkgname", []):
            raise RuntimeError("published .SRCINFO name/version mismatch")
        files = [{"path": name, "contents": self.asset(name).decode("utf-8")},
                 {"path": srcinfo_name, "contents": srcinfo}]
        wanted = {value: None for value in parsed.get("install", [])}
        remote_support = {}
        for key, values in parsed.items():
            if key == "source" or key.startswith("source_"):
                checksums = parsed.get(key.replace("source", "sha256sums", 1), [])
                for index, value in enumerate(values):
                    # Remote upstream sources are described, not downloaded/run.
                    local_name = value.split("::", 1)[0] if "::" in value else value
                    basename = PurePosixPath(local_name).name
                    if basename in self.assets:
                        wanted[basename] = checksums[index] if index < len(checksums) else None
                    elif "://" not in value:
                        wanted[local_name] = checksums[index] if index < len(checksums) else None
                    else:
                        url = value.split("::", 1)[-1]
                        # Fetch static patch/script inputs only from this repo
                        # or the trusted CachyOS GitHub owner, never arbitrary
                        # package-controlled hosts or private network URLs.
                        if re.fullmatch(r"https://raw\.githubusercontent\.com/(?:CachyOS|cachyos|MastaG)/[^\s]+\.(?:patch|diff|sh|install)", url):
                            wanted[basename] = checksums[index] if index < len(checksums) else None
                            remote_support[basename] = url
        for wanted_name in sorted(wanted):
            asset_name = wanted_name
            if asset_name not in self.assets:
                family = {"kernel-stable": "linux-cachyos", "kernel-bore": "linux-cachyos",
                          "kernel-rc": "linux-cachyos-rc", "mesa-git": "mesa-git"}.get(prefix)
                if family and family + "-" + wanted_name in self.assets:
                    asset_name = family + "-" + wanted_name
                elif wanted_name == "config" and prefix + "-config" in self.assets:
                    asset_name = prefix + "-config"
            if wanted_name in remote_support:
                body = get(remote_support[wanted_name])
            elif asset_name in self.assets:
                body = self.asset(asset_name)
            else:
                # Mesa inherits local inputs from a pinned trusted CachyOS
                # packaging checkout, whose URL is published in its info.env.
                info_name = prefix + "-info.env"
                upstream = None
                if info_name in self.assets:
                    info = self.asset(info_name).decode("utf-8")
                    match = re.search(r"^[A-Z0-9_]*PKGBUILD_URL=(https://raw\.githubusercontent\.com/CachyOS/[A-Za-z0-9_-]+/[0-9a-f]{40}/[^\s]+/PKGBUILD)$", info, re.M)
                    if match:
                        upstream = match[1].rsplit("/", 1)[0]
                    # Native Proton retains three files from its pinned
                    # CachyOS packaging checkout and renames the install script.
                    if prefix == "proton-cachyos-native-bc250" and wanted_name in (
                            "compatibilitytool.vdf.template", "ntsync.conf", "proton-cachyos-native-bc250.install"):
                        commit = re.search(r"^PROTON_CACHYOS_NATIVE_BC250_CACHYOS_COMMIT=([0-9a-f]{40})$", info, re.M)
                        if not commit:
                            raise RuntimeError("missing native Proton packaging revision")
                        upstream = "https://raw.githubusercontent.com/CachyOS/CachyOS-PKGBUILDS/" + commit[1] + "/proton-cachyos-native"
                if upstream and PurePosixPath(wanted_name).name == wanted_name:
                    upstream_name = ("proton-cachyos-native.install" if wanted_name == "proton-cachyos-native-bc250.install" else wanted_name)
                    body = get(upstream + "/" + upstream_name)
                else:
                    body = self.repository_file(wanted_name, package["pkgbase"])
            expected_hash = wanted[wanted_name]
            if expected_hash and re.fullmatch(r"[0-9a-f]{64}", expected_hash):
                if hashlib.sha256(body).hexdigest() != expected_hash:
                    raise RuntimeError("packaging source checksum mismatch: " + wanted_name)
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                files.append({"path": wanted_name, "binary_bytes": len(body),
                              "sha256": hashlib.sha256(body).hexdigest()})
            else:
                files.append({"path": wanted_name, "contents": text})
        return {"pkgbuild_sha256": digest, "files": files, "supporting_source_revision": self.revision,
                "origin": "published release assets; local support from recorded source revision"}


def fallback_bc250_names():
    # An uninstrumented pacman can safely pass only when none of its package
    # names could come from BC-250. Never guess for names shared across repos.
    path = Path("/var/lib/pacman/sync/" + REPO + ".db")
    if not path.exists():
        return set()
    names = set()
    with tarfile.open(path) as archive:
        for member in archive:
            if member.name.endswith("/desc"):
                data = archive.extractfile(member).read().decode()
                match = re.search(r"%NAME%\n([^\n]+)", data)
                if match:
                    names.add(match[1])
    return names


def select_transaction(targets, parent=None):
    parent = parent or os.getppid()
    manifest = Path("/run/bc250-codex") / (str(parent) + ".json")
    if not manifest.exists():
        if targets & fallback_bc250_names():
            raise RuntimeError("repository selection unavailable; invoke /usr/local/bin/pacman (or configured yay)")
        return [], []
    status = manifest.lstat()
    if not stat.S_ISREG(status.st_mode) or status.st_uid != 0 or status.st_mode & 0o077:
        raise RuntimeError("insecure transaction manifest")
    transaction = json.loads(manifest.read_text())
    if transaction["pid"] != parent or transaction["root"] != "/":
        raise RuntimeError("transaction identity/root mismatch")
    packages = transaction["packages"]
    if {package["name"] for package in packages} != targets:
        raise RuntimeError("hook targets differ from recorded transaction")
    return [package for package in packages if package["repo"] == REPO], transaction["cachedirs"]


def validate(report):
    if not isinstance(report, dict) or set(report) != {"verdict", "review_complete", "summary", "findings"}:
        raise RuntimeError("invalid review fields")
    if report["verdict"] not in ("allow", "block") or type(report["review_complete"]) is not bool:
        raise RuntimeError("invalid review verdict")
    if not isinstance(report["summary"], str) or not isinstance(report["findings"], list):
        raise RuntimeError("invalid review summary/findings")
    for finding in report["findings"]:
        if not isinstance(finding, dict) or set(finding) != {"package", "file", "severity", "detail"}:
            raise RuntimeError("invalid finding fields")
        if not all(isinstance(value, str) and value.strip() for value in finding.values()):
            raise RuntimeError("invalid finding values")
    return report["verdict"] == "allow" and report["review_complete"] and not report["findings"]


def broker_review(parent, targets):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1200)
        client.connect("/run/bc250-codex/" + str(parent) + ".sock")
        client.sendall((json.dumps({"targets": sorted(targets)}) + "\n").encode())
        with client.makefile("r") as stream:
            for line in stream:
                event = json.loads(line)
                if "output" in event:
                    print(event["output"], end="", flush=True)
                elif "exit_code" in event:
                    if event["exit_code"] != 0:
                        raise RuntimeError("review helper rejected this transaction")
                    return
    raise RuntimeError("review helper disconnected without a verdict")


def main():
    if os.environ.get("NO_PACKAGE_REVIEW") == "true":
        print("[bc250-codex] Review disabled by NO_PACKAGE_REVIEW=true")
        return
    targets = set(sys.stdin.read().splitlines())
    worker = len(sys.argv) == 3 and sys.argv[1] == "--worker"
    parent = int(sys.argv[2]) if worker else os.getppid()
    packages, cachedirs = select_transaction(targets, parent=parent)
    if not packages:
        print("[bc250-codex] Trusted repository/local packages; no review needed.")
        return
    if not worker:
        # The socket helper runs outside pacman's hook network namespace.
        broker_review(parent, targets)
        return
    evidence = []
    archives = []
    for package in packages:
        filename = package["filename"]
        if PurePosixPath(filename).name != filename or not re.fullmatch(r"[0-9a-f]{64}", package["sha256"]):
            raise RuntimeError("invalid selected package filename/checksum")
        candidates = [Path(directory) / filename for directory in cachedirs]
        matches = [path for path in candidates if path.is_file() and sha256(path) == package["sha256"]]
        if not matches:
            raise RuntimeError("selected package archive missing from cache: " + filename)
        archives.append((matches[0], package["sha256"]))
        accepted = match_bc250(package)
        if accepted:
            # Full archive SHA256 pins .BUILDINFO, scripts, files and permissions.
            notify_skipped(accepted, "[bc250-codex]")
            continue
        evidence.append(archive_evidence(matches[0], package))
    if not evidence:
        print("[bc250-codex] All BC-250 packages match documented accepted exceptions.")
        return
    sources = Sources()
    recipes = {}
    for package in evidence:
        digest = package["pkgbuild_sha256"]
        if digest not in recipes:
            recipes[digest] = sources.for_package(package)
        else:
            # Ensure split packages are actually listed in the shared recipe.
            srcinfo = fields(recipes[digest]["files"][1]["contents"])
            if package["package"]["name"] not in srcinfo.get("pkgname", []):
                raise RuntimeError("split package not listed in matching .SRCINFO")
    payload = json.dumps({"repository": REPO, "packages": evidence, "packaging_sources": recipes})
    if len(payload.encode()) > MAX_EVIDENCE:
        raise RuntimeError("combined review exceeds evidence size limit")
    names = ", ".join(package["package"]["name"] for package in evidence)
    print("[bc250-codex] Reviewing package contents + packaging sources together: " + names, flush=True)
    # The untrusted evidence/AI process never runs as root. Pass data via stdin.
    result = subprocess.run(
        ["/usr/bin/runuser", "-u", "ilma4", "--", "/usr/bin/env", "-i",
         "HOME=/home/ilma4", "USER=ilma4", "LOGNAME=ilma4",
         "PATH=/home/ilma4/.local/bin:/usr/local/bin:/usr/bin",
         "/usr/bin/python3", SESSION], input=payload, text=True,
        capture_output=True, timeout=660)
    if result.returncode:
        raise RuntimeError("Codex session failed: " + result.stderr[-2000:])
    response = json.loads(result.stdout)
    report = response["report"]
    allowed = validate(report)
    print("[bc250-codex] " + report["summary"])
    for finding in report["findings"]:
        print("[bc250-codex] {severity}: {package}: {file}: {detail}".format(**finding))
    print("[bc250-codex] Report: " + response["report_path"])
    if not allowed:
        raise RuntimeError("security review blocked this transaction")
    for archive, expected_hash in archives:
        if sha256(archive) != expected_hash:
            raise RuntimeError("package archive changed during review")
    print("[bc250-codex] ALLOWED: " + names)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("[bc250-codex] BLOCKED: " + str(error), file=sys.stderr)
        sys.exit(1)
