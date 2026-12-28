#!/usr/bin/env python3
"""Run with: nix develop -c python3 tests/services/update-immich.py"""

from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


UTILS = Path(__file__).resolve().parents[2] / "utils"
sys.path.insert(0, str(UTILS))
SPEC = spec_from_file_location("update_immich", UTILS / "update-immich.py")
updater = module_from_spec(SPEC)
SPEC.loader.exec_module(updater)

LOCAL = """\
services:
  server:
    image: "server:old"
    env_file:
      - "${IMMICH_ENV_FILE}"
    networks:
      default: null
  redis:
    image: redis:old
"""
UPSTREAM = """\
services:
  server:
    image: server:new
    env_file: .env
  redis:
    image: redis:new
"""


class UpdateImmichTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        directory = Path("hosts/nas/docker-services/immich")
        (self.root / directory).mkdir(parents=True)
        self.nix, self.compose, self.env = (
            directory / name for name in ("immich.nix", "docker-compose.yml", ".env")
        )
        self.original = {
            self.nix: b'  immich-version = "v1.0.0"; # pinned\n',
            self.compose: LOCAL.encode(),
            self.env: b"# Local settings\r\n  IMMICH_VERSION=v1.0.0\r\nKEEP=yes\r\n",
        }
        for path, data in self.original.items():
            (self.root / path).write_bytes(data)

        self.latest = "v2.0.0"
        self.body = "## Improvements\nNo breaking changes."
        self.upstream = UPSTREAM
        self.urls = []
        http = patch.object(updater.github, "download_text", side_effect=self.download)
        commit = patch.object(updater.subprocess, "run")
        self.addCleanup(http.stop)
        self.addCleanup(commit.stop)
        http.start()
        self.commit = commit.start()
        self.commit.return_value.returncode = 0
        self.stdout = StringIO()
        output = redirect_stdout(self.stdout)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def download(self, url):
        self.urls.append(url)
        if url.endswith("/latest"):
            return json.dumps({"tag_name": self.latest})
        if url.endswith("&page=1"):
            return json.dumps([
                {"tag_name": "v2.0.0", "body": self.body, "published_at": "2026-02-01"},
                {"tag_name": "v1.9.9", "name": "Preview", "body": "Manual migration"},
            ])
        if url.endswith("&page=2"):
            return json.dumps([
                {"tag_name": "v1.5.0", "created_at": "2026-01-01"},
                {"tag_name": "v1.0.0"},
            ])
        if url.endswith("/docker-compose.yml"):
            raise updater.UpdateError("GitHub API/network error: 404 Not Found")
        if url.endswith("/docker-compose.yaml"):
            return self.upstream
        self.fail(f"Unexpected URL: {url}")

    def assert_no_changes(self):
        for path, data in self.original.items():
            self.assertEqual((self.root / path).read_bytes(), data)
        self.commit.assert_not_called()

    def test_dry_run_fetches_paginated_changelog_and_falls_back_to_yaml_asset(self):
        updater.main(["--dry-run"], self.root)
        self.assert_no_changes()
        output = self.stdout.getvalue()
        self.assertLess(output.index("## v1.5.0"), output.index("## v2.0.0"))
        self.assertNotIn("Manual migration", output)
        self.assertIn("Downloaded upstream docker-compose.yaml", output)
        self.assertIn("Would update", output)

    def test_apply_writes_all_three_files_and_commits_only_those_paths(self):
        updater.main([], self.root)
        self.assertEqual((self.root / self.nix).read_text(), '  immich-version = "v2.0.0"; # pinned\n')
        self.assertEqual(
            (self.root / self.compose).read_text(),
            LOCAL.replace("server:old", "server:new").replace("redis:old", "redis:new"),
        )
        self.assertEqual(
            (self.root / self.env).read_bytes(),
            b"# Local settings\n# IMMICH_VERSION is managed by immich-version in immich.nix.\nKEEP=yes\n",
        )
        self.commit.assert_called_once_with(
            ["jj", "commit", "-m", "update immich from v1.0.0 to v2.0.0",
             str(self.nix), str(self.compose), str(self.env)],
            cwd=self.root,
        )

        self.commit.reset_mock()
        self.urls.clear()
        updater.main(["--apply"], self.root)
        self.commit.assert_not_called()
        self.assertFalse(any("per_page=" in url for url in self.urls))

    def test_breaking_notes_block_write_and_download_unless_forced(self):
        self.body = "## Improvements\nNo breaking changes.\r\n  ## Manual action\r\nMigrate data."
        with self.assertRaises(SystemExit) as error:
            updater.main([], self.root)
        self.assertEqual(error.exception.code, 1)
        self.assert_no_changes()
        self.assertFalse(any("releases/download" in url for url in self.urls))
        updater.main(["--force"], self.root)
        self.commit.assert_called_once()

    def test_same_version_still_repairs_compose_and_env(self):
        self.latest = "v1.0.0"
        updater.main([], self.root)
        self.assertFalse(any("per_page=" in url for url in self.urls))
        self.assertEqual((self.root / self.nix).read_bytes(), self.original[self.nix])
        self.assertNotEqual((self.root / self.compose).read_bytes(), self.original[self.compose])
        self.assertNotEqual((self.root / self.env).read_bytes(), self.original[self.env])
        self.commit.assert_called_once()

    def test_refuses_nix_interpolation_in_release_tag(self):
        self.latest = "v2.0.0-${builtins.currentSystem}"
        with self.assertRaisesRegex(RuntimeError, "will not quote safely"):
            updater.main([], self.root)
        self.assert_no_changes()
        self.assertEqual(len(self.urls), 1)

    def test_refuses_service_mismatch_even_when_forced(self):
        for expected, upstream in (
            ("missing locally: cache", UPSTREAM.replace("  redis:", "  cache:")),
            ("missing upstream: redis", UPSTREAM.split("  redis:")[0]),
        ):
            with self.subTest(expected=expected):
                self.upstream = upstream
                with self.assertRaisesRegex(updater.UpdateError, expected):
                    updater.main(["--force"], self.root)
                self.assert_no_changes()


if __name__ == "__main__":
    unittest.main()
