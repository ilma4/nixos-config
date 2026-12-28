#!/usr/bin/env python3

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utils" / "lib" / "deploy-all"))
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

    def test_pi_reads_global_package_registrations_and_extension_entry_points(self):
        root = self.home / ".pi/agent"
        self.put(root / "settings.json", json.dumps({
            "packages": [
                {"source": "npm:@scope/managed@1.2.0", "extensions": ["*"]},
                "npm:extra@2",
                "https://github.com/me/managed.git@main",
                "https://user:token@private.example/some/repo.git",
            ],
            "extensions": ["../outside.ts", "./extensions/extra.js", "./extra-dir", "builtin:session-name"],
        }))
        self.put(root / "extensions/managed.ts")
        self.put(root / "extensions/extra.js")
        self.put(root / "extensions/folder/index.ts")
        self.put(root / "extensions/manifest/package.json", '{"pi":{"extensions":["./src/main.ts"]}}')
        self.put(root / "extensions/manifest/src/main.ts")
        self.put(root / "extra-dir/another.js")
        self.put(root / "extensions/extra.js.bak")
        self.put(root / "extensions/not-an-extension/nested/index.ts")
        (root / "extensions/store.ts").symlink_to("/nix/store/fake-store-extension.ts")
        self.put(root / "tmp/extensions/cached/index.ts")
        self.put(root.parent / "outside.ts")
        with patch.dict(os.environ, PI_CODING_AGENT_DIR=""):
            directory, items = deploy_inventory.inventory("pi", {
                "home": str(self.home),
                "packages": ["npm:@scope/managed", "git:github.com/me/managed"],
                "files": [".pi/agent/extensions/managed.ts"],
            })
        self.assertEqual(directory, str(root))
        self.assertEqual(items, {
            "Pi packages": ["git:private.example/some/repo", "npm:extra"],
            "Extensions": [str(root.parent / "outside.ts"), "extensions/extra.js", "extensions/folder/index.ts",
                           "extensions/manifest/src/main.ts", "extra-dir/another.js"],
        })


if __name__ == "__main__":
    unittest.main()
