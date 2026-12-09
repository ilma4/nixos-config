"""Read-only, stdlib-only inventories; also run via python3 -c on remote hosts."""

import json
import os
from pathlib import Path
import re
import stat
import sys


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
        return json.loads(path.read_text())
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


def inventory(app, settings):
    if app == "zed":
        return zed_inventory(settings)
    raise ValueError(f"Unknown inventory: {app}")


if __name__ == "__main__":
    print(json.dumps(inventory(sys.argv[1], json.loads(sys.argv[2]))))
