#!/usr/bin/env python3

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils"))
import deploy_inventory


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def put(self, path, text=""):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_zed_linux_extensions_and_downloads(self):
        data = self.home / "custom share"
        zed = data / "zed"
        self.put(zed / "extensions/installed/nix/extension.toml")
        self.put(zed / "extensions/installed/extra/extension.toml")
        self.put(zed / "extensions/staging/unfinished/extension.toml")
        self.put(zed / "extensions/work/nix/server/nixd")
        self.put(zed / "languages/ruff/ruff")
        self.put(zed / "languages/only-metadata/cached.metadata")
        self.put(zed / "debug_adapters/foo/executable")
        self.put(zed / "external_agents/registry/icons/ignored.svg")
        self.put(zed / "prettier/node_modules/prettier/package.json", "{}")
        self.put(zed / "prettier/package.json", '{"dependencies":{"prettier":"3"}}')
        self.put(zed / "node/node-v20-linux-x64/bin/node")
        self.put(zed / "node/cache/_cacache/cache-entry")
        server = zed / "languages/js"
        self.put(server / "package.json", json.dumps({"dependencies": {"@scope/lsp": "1", "missing": "2"}}))
        self.put(server / "node_modules/@scope/lsp/package.json", "{}")
        self.put(server / "node_modules/transitive/package.json", "{}")
        (zed / "languages/managed").symlink_to("/nix/store/fake-tool")
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_DATA_HOME=str(data)):
            root, items = deploy_inventory.inventory("zed", {
                "home": str(self.home), "dataHome": str(self.home / ".local/share"), "extensions": ["nix"],
            })
        self.assertEqual(root, str(zed))
        self.assertEqual(items, {
            "Extensions": ["extra"],
            "Language servers": ["languages/js", "languages/ruff"],
            "Formatters": ["prettier"],
            "Other tools": ["extensions/work/nix", "debug_adapters/foo"],
            "Node.js / npm runtime": ["node-v20-linux-x64"],
            "npm packages": ["@scope/lsp (languages/js)", "prettier (prettier)"],
        })

    def test_zed_uses_macos_data_directory(self):
        zed = self.home / "Library/Application Support/Zed"
        self.put(zed / "extensions/installed/extra/extension.toml")
        with patch.object(sys, "platform", "darwin"):
            directory, items = deploy_inventory.inventory("zed", {"home": str(self.home), "extensions": []})
        self.assertEqual(directory, str(zed))
        self.assertEqual(items["Extensions"], ["extra"])


if __name__ == "__main__":
    unittest.main()
