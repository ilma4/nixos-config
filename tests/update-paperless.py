#!/usr/bin/env python3

from contextlib import redirect_stdout
import importlib.util
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


UTILS = Path(__file__).resolve().parents[1] / "utils"
sys.path.insert(0, str(UTILS))
import http_client

spec = importlib.util.spec_from_file_location("update_paperless", UTILS / "update-paperless.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)

COMPOSE = b"""\
services:
  broker: {image: "docker.io/valkey/valkey:9-alpine"}
  webserver:
    image: ghcr.io/paperless-ngx/paperless-ngx:latest
  tika:
    image: 'docker.io/apache/tika:3.3.1.0'
  gotenberg: {image: docker.io/gotenberg/gotenberg:8.38}
"""
UPDATED = b"""\
  valkey-version = "9-alpine"; # broker
  paperless-version = "3.5.1";
  paperless-gpt-version = "v0.31.0";
  tika-version = "3.3.1.0";
  gotenberg-version = "8.38";
"""
ORIGINAL = UPDATED.replace(b'"3.5.1"', b'"3.5.0"').replace(b'"9-alpine"', b'"8-alpine"')


class PaperlessUpdateTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / updater.CONFIG
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(ORIGINAL)
        self.enterContext(patch.object(updater, "ROOT", root))
        self.http = self.enterContext(patch.object(http_client, "urlopen", side_effect=self.open_url))
        self.commit = self.enterContext(patch.object(
            updater.subprocess, "run", return_value=CompletedProcess([], 0)
        ))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.compose = COMPOSE
        self.gpt_status = 200

    def open_url(self, request, *, timeout):
        self.assertEqual(timeout, 30)
        prefix = "https://api.github.com/repos/"
        if request.full_url == f"{prefix}{updater.PAPERLESS}/releases/latest":
            return BytesIO(json.dumps({"tag_name": "v3.5.1"}).encode())
        if request.full_url == f"{prefix}{updater.PAPERLESS_GPT}/releases/latest":
            return BytesIO(json.dumps({"tag_name": "v0.31.0"}).encode())
        if request.full_url == f"https://hub.docker.com/v2/repositories/{updater.PAPERLESS_GPT}/tags/v0.31.0":
            if self.gpt_status != 200:
                raise HTTPError(request.full_url, self.gpt_status, "Not Found", {}, None)
            return BytesIO()
        if request.full_url == (
            f"https://raw.githubusercontent.com/{updater.PAPERLESS}/v3.5.1"
            "/docker/compose/docker-compose.sqlite-tika.yml"
        ):
            return BytesIO(self.compose)
        self.fail(f"Unexpected URL: {request.full_url}")

    def test_dry_run_does_not_write_or_commit(self):
        updater.main(["--dry-run"])
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertIn(f"Would update {self.path}", self.output.getvalue())
        self.commit.assert_not_called()

    def test_default_apply_commits_only_paperless_config(self):
        updater.main([])
        self.assertEqual(self.path.read_bytes(), UPDATED)
        self.commit.assert_called_once_with(
            ["jj", "commit", "-m",
             "update paperless services\n\nvalkey: 8-alpine -> 9-alpine\npaperless: 3.5.0 -> 3.5.1",
             str(updater.CONFIG)],
            cwd=updater.ROOT,
        )

    def test_github_token_is_only_sent_to_api_and_not_forwarded_on_redirect(self):
        with patch.dict(os.environ, GITHUB_TOKEN=" ", GH_TOKEN="test-token"):
            updater.main(["--dry-run"])
        self.assertEqual(self.http.call_count, 4)
        for call in self.http.call_args_list:
            request = call.args[0]
            if request.host == "api.github.com":
                self.assertEqual(request.unredirected_hdrs.get("Authorization"), "Bearer test-token")
                self.assertNotIn("Authorization", request.headers)
            else:
                self.assertIsNone(request.get_header("Authorization"))

    def test_noop_does_not_commit(self):
        self.path.write_bytes(UPDATED)
        updater.main(["--apply"])
        self.assertIn("Already up to date.", self.output.getvalue())
        self.commit.assert_not_called()

    def test_docker_hub_rejection_leaves_config_untouched(self):
        self.gpt_status = 404
        with self.assertRaisesRegex(RuntimeError, r"paperless-gpt image tag .*: 404 Not Found"):
            updater.main([])
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.commit.assert_not_called()

    def test_unexpected_image_leaves_config_untouched(self):
        self.compose = COMPOSE.replace(b"docker.io/apache/tika", b"example.org/tika")
        with self.assertRaisesRegex(RuntimeError, "Unexpected upstream image for tika"):
            updater.main([])
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.commit.assert_not_called()

    def test_invalid_tag_and_missing_or_duplicate_assignments(self):
        assignments = (("paperless-version", "3.5.1"),)
        for contents, versions, message in (
            (ORIGINAL, (("paperless-version", "a/b"),), "Invalid image tag"),
            (b"", assignments, "was not found"),
            (ORIGINAL * 2, assignments, "is not unique"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                updater.update_assignments(contents.decode(), versions)


if __name__ == "__main__":
    unittest.main()
