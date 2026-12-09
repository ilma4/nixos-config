"""Read-only, stdlib-only inventories; also run via python3 -c on remote hosts."""

import json
import os
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlsplit


def children(directory):
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []


def unmanaged(path):
    return not path.resolve().is_relative_to("/nix/store")


def entries(directory):
    return [path for path in children(directory)
            if not path.name.startswith(".") and unmanaged(path)]


def file_exists(path):
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error


def scan_error(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def npm_packages(root, directory):
    for folder, dirs, _ in os.walk(directory, onerror=scan_error):
        folder = Path(folder)
        if "node_modules" in dirs and unmanaged(folder / "node_modules"):
            # Zed runs npm install in isolated projects. Report direct installs,
            # not every transitive dependency hoisted into node_modules.
            manifest = read_json(folder / "package.json")
            for name in sorted(manifest.get("dependencies", {})):
                if not re.fullmatch(r"(?:@[\w.-]+/)?[\w][\w.-]*", name):
                    continue
                package = folder / "node_modules" / name / "package.json"
                if unmanaged(package) and file_exists(package):
                    yield f"{name} ({folder.relative_to(root)})"
        dirs[:] = [name for name in dirs if name not in ("node_modules", "cache", "registry")
                   and not name.startswith(".") and unmanaged(folder / name)]


def has_download(directory):
    if not directory.is_dir():
        return file_exists(directory) and not directory.name.endswith(".metadata")
    for folder, dirs, files in os.walk(directory, onerror=scan_error):
        parent = Path(folder)
        dirs[:] = [name for name in dirs if not name.startswith(".") and unmanaged(parent / name)]
        if any(not name.startswith(".") and not name.endswith(".metadata")
               and unmanaged(parent / name) and file_exists(parent / name) for name in files):
            return True
    return False


def zed_inventory(settings):
    home = Path(settings["home"])
    if sys.platform == "darwin":
        root = home / "Library/Application Support/Zed"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or settings["dataHome"]) / "zed"
    extensions = [
        path.name for path in entries(root / "extensions/installed")
        if path.name not in settings["extensions"] and file_exists(path / "extension.toml")
    ]
    inventories = {"Extensions": extensions}
    for category, directories in (
        ("Language servers", [root / "languages"]),
        ("Formatters", [root / "formatters"]),
        ("Other tools", [root / name for name in (
            "extensions/work", "debug_adapters", "external_agents", "copilot", "devcontainer", "remote_servers"
        )]),
    ):
        inventories[category] = [
            str(path.relative_to(root)) for directory in directories for path in entries(directory)
            if path.name != "registry" and has_download(path)
        ]
    prettier = root / "prettier"
    if unmanaged(prettier) and file_exists(prettier / "node_modules/prettier/package.json"):
        inventories["Formatters"].append("prettier")
    inventories["Node.js / npm runtime"] = [
        path.name for path in entries(root / "node") if path.name.startswith("node-")
        and (file_exists(path / "bin/node") or file_exists(path / "bin/npm"))
    ]
    inventories["npm packages"] = sorted({
        package for directory in ("languages", "extensions/work", "debug_adapters", "external_agents",
                                  "prettier", "formatters", "copilot", "devcontainer")
        if unmanaged(root / directory)
        for package in npm_packages(root, root / directory)
    })
    return str(root), inventories


def pi_source(source, root):
    """Compare registrations by package identity, independent of pin or Git URL spelling."""
    if not isinstance(source, str) or not source:
        raise ValueError("Invalid package source in Pi settings")
    if source.startswith("npm:"):
        # A scoped name starts with @; split off a possible version only after it.
        spec = source[4:].strip()
        end = spec.find("@", 1)
        name = spec if end < 0 else spec[:end]
        if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name):
            raise ValueError("Invalid npm package source in Pi settings")
        return f"npm:{name}"
    if source.startswith(("git:", "https://", "http://", "ssh://", "git://", "git@")):
        remote = source.removeprefix("git:")
        if "://" not in remote:
            remote = "https://" + re.sub(r"^[^/@]+@([^/:]+):", r"\1/", remote)
        url = urlsplit(remote)
        repo = url.path.split("@", 1)[0].strip("/").removesuffix(".git")
        if not url.hostname or not repo:
            raise ValueError("Invalid Git package source in Pi settings")
        # Do not expose credentials embedded in an HTTPS URL.
        return f"git:{url.hostname}/{repo}"
    return Path(os.path.abspath(root / Path(source).expanduser()))


def pi_entrypoints(directory):
    manifest = read_json(directory / "package.json").get("pi")
    if isinstance(manifest, dict):
        declared = [Path(os.path.abspath(directory / entry)) for entry in manifest.get("extensions") or []]
        if found := [path for path in declared if file_exists(path)]:
            return found
    for name in ("index.ts", "index.js"):
        if file_exists(directory / name):
            return [directory / name]
    return []


def pi_extensions(directory):
    if found := pi_entrypoints(directory):
        yield from found
        return
    for path in entries(directory):
        if path.is_dir() and path.name != "node_modules":
            yield from pi_entrypoints(path)
        elif path.suffix in (".ts", ".js") and file_exists(path):
            yield path


def pi_inventory(settings):
    home = Path(settings["home"])
    root = Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi/agent").expanduser().absolute()
    live = read_json(root / "settings.json")
    managed_files = {home / path for path in settings["files"]}

    def unconfigured(path):
        return path not in managed_files and unmanaged(path)

    def display(path):
        return str(path.relative_to(root) if path.is_relative_to(root) else path)

    managed_packages = {pi_source(source, root) for source in settings["packages"]}
    packages = set()
    for entry in live.get("packages") or []:
        source = entry["source"] if isinstance(entry, dict) else entry
        package = pi_source(source, root)
        if package not in managed_packages:
            if isinstance(package, Path):
                if unconfigured(package) and package.exists():
                    packages.add(display(package))
            else:
                # Pi records global installs in settings.json; unused caches
                # and the release's bundled node_modules are not registrations.
                packages.add(package)

    paths = set(pi_extensions(root / "extensions"))
    for source in live.get("extensions") or []:
        if source.startswith(("builtin:", "!", "+", "-")) or "*" in source or "?" in source:
            continue  # These select existing resources; they don't install new ones.
        path = Path(os.path.abspath(root / Path(source).expanduser()))
        if path.is_dir():
            paths.update(pi_extensions(path))
        elif file_exists(path):
            paths.add(path)
    extensions = {display(path) for path in paths if unconfigured(path)}
    return str(root), {"Pi packages": sorted(packages), "Extensions": sorted(extensions)}


def inventory(app, settings):
    if app == "zed":
        return zed_inventory(settings)
    if app == "pi":
        return pi_inventory(settings)
    raise ValueError(f"Unknown inventory: {app}")


if __name__ == "__main__":
    settings = json.loads(sys.argv[2])
    if Path.home().resolve() != Path(settings["home"]).resolve():
        sys.exit(f"Inventory must run as the user with home {settings['home']}")
    print(json.dumps(inventory(sys.argv[1], settings)))
