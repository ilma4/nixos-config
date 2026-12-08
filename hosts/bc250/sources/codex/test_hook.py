#!/usr/bin/python3
import contextlib
from compression import zstd
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("hook", Path(__file__).with_name("hook.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        review_env = patch.dict(os.environ, {"NO_PACKAGE_REVIEW": "false"})
        review_env.start()
        self.addCleanup(review_env.stop)
        argv = patch.object(hook.sys, "argv", ["hook.py", "--worker", "123"])
        argv.start()
        self.addCleanup(argv.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.recipe = "pkgname=fixture\npkgver=1\npkgrel=1\npackage() { :; }\n"
        self.package = {"repo": hook.REPO, "name": "fixture", "version": "1-1", "filename": "fixture.pkg.tar.zst"}
        self.archive = self.root / self.package["filename"]
        self.create_archive()

    def create_archive(self, extra=None):
        files = {".PKGINFO": "pkgname = fixture\npkgbase = fixture\npkgver = 1-1\n",
                 ".BUILDINFO": "pkgbuild_sha256sum = " + hashlib.sha256(self.recipe.encode()).hexdigest() + "\n",
                 ".INSTALL": "post_install() { echo fixture; }\n",
                 "usr/lib/systemd/system/fixture.service": "[Service]\nExecStart=/usr/bin/fixture\n",
                 "usr/share/glvnd/egl_vendor.d/fixture.json": '{"library_path":"libfixture.so"}',
                 "usr/share/drirc.d/fixture.conf": '<driconf/>',
                 "usr/bin/fixture": "#!/bin/sh\necho fixture\n"}
        files.update(extra or {})
        with zstd.open(self.archive, "wb") as stream, tarfile.open(fileobj=stream, mode="w|") as archive:
            for name, body in files.items():
                data = body.encode()
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = 0o755 if name == "usr/bin/fixture" else 0o644
                archive.addfile(member, io.BytesIO(data))
        self.package["sha256"] = hook.sha256(self.archive)

    def test_archive_both_sources_and_contents(self):
        evidence = hook.archive_evidence(self.archive, self.package)
        self.assertEqual(evidence["pkgbuild_sha256"], hashlib.sha256(self.recipe.encode()).hexdigest())
        paths = {file["path"] for file in evidence["files"]}
        self.assertTrue({".INSTALL", "usr/bin/fixture", "usr/lib/systemd/system/fixture.service",
                         "usr/share/glvnd/egl_vendor.d/fixture.json", "usr/share/drirc.d/fixture.conf"} <= paths)

    def test_checksum_mismatch(self):
        self.package["sha256"] = "0" * 64
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            hook.archive_evidence(self.archive, self.package)

    def test_archive_identity(self):
        self.package["version"] = "2-1"
        with self.assertRaisesRegex(RuntimeError, "version mismatch"):
            hook.archive_evidence(self.archive, self.package)

    def test_unsafe_archive_path(self):
        self.create_archive({"../../root/evil": "bad"})
        with self.assertRaisesRegex(RuntimeError, "unsafe archive path"):
            hook.archive_evidence(self.archive, self.package)

    def test_recipe_hash_must_match(self):
        sources = object.__new__(hook.Sources)
        sources.recipes = {}
        with self.assertRaisesRegex(RuntimeError, "matches .BUILDINFO"):
            sources.for_package(hook.archive_evidence(self.archive, self.package))

    def test_verdicts_fail_closed(self):
        report = {"verdict": "allow", "review_complete": True, "summary": "test", "findings": []}
        self.assertTrue(hook.validate(report))
        report["findings"] = [{"package": "fixture", "file": "PKGBUILD", "severity": "low", "detail": "security concern"}]
        self.assertFalse(hook.validate(report))
        report["findings"] = []
        report["review_complete"] = False
        self.assertFalse(hook.validate(report))
        report["review_complete"] = "true"
        with self.assertRaises(RuntimeError):
            hook.validate(report)
        with self.assertRaises(RuntimeError):
            hook.validate({"verdict": "allow"})

    def test_trusted_repo_skips_codex(self):
        with patch.object(hook, "select_transaction", return_value=([], [])), \
             patch.object(hook.sys, "stdin", io.StringIO("bash\n")), \
             patch.object(hook.subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
            hook.main()
            run.assert_not_called()

    def test_explicit_bypass_skips_all_checks(self):
        with patch.dict(os.environ, {"NO_PACKAGE_REVIEW": "true"}), \
             patch.object(hook, "select_transaction") as select, \
             patch.object(hook.subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
            hook.main()
            select.assert_not_called()
            run.assert_not_called()

    def test_other_values_keep_checks_enabled(self):
        for value in ("", "false", "TRUE", "1"):
            with self.subTest(value=value), patch.dict(os.environ, {"NO_PACKAGE_REVIEW": value}), \
                 patch.object(hook, "select_transaction", return_value=([], [])) as select, \
                 patch.object(hook.sys, "stdin", io.StringIO("bash\n")), \
                 contextlib.redirect_stdout(io.StringIO()):
                hook.main()
                select.assert_called_once()

    def test_one_session_for_both_inputs(self):
        evidence = hook.archive_evidence(self.archive, self.package)
        recipe = {"files": [{"path": "PKGBUILD", "contents": self.recipe},
                            {"path": ".SRCINFO", "contents": "pkgname = fixture\n"}]}
        report = {"verdict": "allow", "review_complete": True, "summary": "safe", "findings": []}
        response = subprocess.CompletedProcess([], 0, json.dumps({"report": report, "report_path": "/tmp/report"}), "")
        with patch.object(hook, "select_transaction", return_value=([self.package], [str(self.root)])), \
             patch.object(hook, "Sources") as sources, patch.object(hook.sys, "stdin", io.StringIO("fixture\n")), \
             patch.object(hook.subprocess, "run", return_value=response) as run, contextlib.redirect_stdout(io.StringIO()):
            sources.return_value.for_package.return_value = recipe
            hook.main()
            run.assert_called_once()
            payload = json.loads(run.call_args.kwargs["input"])
            self.assertEqual(payload["packages"][0]["files"], evidence["files"])
            self.assertIn("packaging_sources", payload)
            self.assertIn("/usr/bin/runuser", run.call_args.args[0])

    def test_failed_session_blocks(self):
        with patch.object(hook, "select_transaction", return_value=([self.package], [str(self.root)])), \
             patch.object(hook, "Sources"), patch.object(hook.sys, "stdin", io.StringIO("fixture\n")), \
             patch.object(hook.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 660)), \
             patch.object(hook.json, "dumps", return_value="{}"), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.TimeoutExpired):
                hook.main()

    def test_selected_repository_is_exact(self):
        manifest = self.root / "transaction.json"
        fake = {"pid": 123, "root": "/", "cachedirs": [str(self.root)], "packages": [
            {"repo": "cachyos-v3", "name": "mesa"}, {"repo": hook.REPO, "name": "fixture"}]}
        manifest.write_text(json.dumps(fake))
        # Simulate root-owned manifest stat, while keeping the test unprivileged.
        class Manifest:
            def __truediv__(self, value): return self
            def exists(self): return True
            def lstat(self):
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=0o100600, st_uid=0)
            def read_text(self): return manifest.read_text()
        with patch.object(hook, "Path", return_value=Manifest()):
            selected, _ = hook.select_transaction({"mesa", "fixture"}, parent=123)
            self.assertEqual(selected, [{"repo": hook.REPO, "name": "fixture"}])
            with self.assertRaisesRegex(RuntimeError, "differ"):
                hook.select_transaction({"mesa"}, parent=123)


if __name__ == "__main__":
    unittest.main()
