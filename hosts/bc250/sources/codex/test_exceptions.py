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
import tempfile
import unittest
from unittest.mock import patch

import exception_policy as policy
spec = importlib.util.spec_from_file_location("hook", Path(__file__).with_name("hook.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


class ExceptionTests(unittest.TestCase):
    def setUp(self):
        self.aur = {"kind": "aur", "id": "aur-test", "package": "fixture", "version": "1-1",
                    "source_digest": "a" * 64, "pkgbuild_sha256": "b" * 64}
        self.bc = {"kind": "bc250", "id": "bc-test", "package": "fixture", "version": "1-1",
                   "archive_sha256": "c" * 64, "pkgbuild_sha256": "b" * 64}
        self.entries = [self.aur, self.bc]

    def test_aur_full_source_fingerprint(self):
        self.assertEqual(policy.match_aur("a" * 64, "b" * 64, self.entries), self.aur)
        self.assertIsNone(policy.match_aur("d" * 64, "b" * 64, self.entries))
        self.assertIsNone(policy.match_aur("a" * 64, "d" * 64, self.entries))

    def test_bc_package_version_archive_and_repo(self):
        package = {"repo": "bc250-cachyos", "name": "fixture", "version": "1-1", "sha256": "c" * 64}
        self.assertEqual(policy.match_bc250(package, self.entries), self.bc)
        for field, changed in (("name", "other"), ("version", "2-1"), ("sha256", "d" * 64), ("repo", "extra")):
            with self.subTest(field=field):
                self.assertIsNone(policy.match_bc250({**package, field: changed}, self.entries))

    def test_missing_policy_runs_normal_review(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(policy, "POLICY", Path(temp) / "missing.json"):
            self.assertEqual(policy.load(), [])

    def test_user_owned_policy_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "exceptions.json"
            path.write_text(json.dumps({"format_version": 1, "exceptions": []}))
            with patch.object(policy, "POLICY", path):
                with self.assertRaises(RuntimeError):
                    policy.load()

    def test_exact_archive_skips_codex_but_changed_archive_blocks(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "fixture.pkg.tar.zst"
            archive.write_bytes(b"the reviewed immutable archive")
            expected = {"repo": "bc250-cachyos", "name": "fixture", "version": "1-1",
                        "filename": archive.name, "sha256": hook.sha256(archive)}
            with patch.dict(os.environ, {"NO_PACKAGE_REVIEW": "false"}), \
                 patch.object(hook.sys, "argv", ["hook.py", "--worker", "123"]), \
                 patch.object(hook.sys, "stdin", io.StringIO("fixture\n")), \
                 patch.object(hook, "select_transaction", return_value=([expected], [temp])), \
                 patch.object(hook, "match_bc250", return_value=self.bc), \
                 patch.object(hook, "archive_evidence") as inspect, \
                 patch.object(hook, "Sources") as sources, \
                 patch.object(hook.subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
                hook.main()
                inspect.assert_not_called(); sources.assert_not_called(); run.assert_not_called()
                archive.write_bytes(b"changed archive")
                hook.sys.stdin = io.StringIO("fixture\n")
                with self.assertRaisesRegex(RuntimeError, "missing from cache"):
                    hook.main()

    def test_exception_does_not_bypass_new_findings_in_mixed_transaction(self):
        with tempfile.TemporaryDirectory() as temp:
            packages = []
            for name in ("accepted", "new-package"):
                archive = Path(temp) / (name + ".pkg.tar.zst")
                archive.write_bytes(name.encode())
                packages.append({"repo": "bc250-cachyos", "name": name, "version": "1-1",
                                 "filename": archive.name, "sha256": hook.sha256(archive)})
            evidence = {"package": packages[1], "pkgbuild_sha256": "d" * 64, "files": []}
            report = {"verdict": "block", "review_complete": True, "summary": "new concern",
                      "findings": [{"package": "new-package", "file": ".INSTALL",
                                    "severity": "high", "detail": "new unaccepted security concern"}]}
            response = subprocess.CompletedProcess([], 0, json.dumps({"report": report, "report_path": "/tmp/report"}), "")
            with patch.dict(os.environ, {"NO_PACKAGE_REVIEW": "false"}), \
                 patch.object(hook.sys, "argv", ["hook.py", "--worker", "123"]), \
                 patch.object(hook.sys, "stdin", io.StringIO("accepted\nnew-package\n")), \
                 patch.object(hook, "select_transaction", return_value=(packages, [temp])), \
                 patch.object(hook, "match_bc250", side_effect=lambda p: self.bc if p["name"] == "accepted" else None), \
                 patch.object(hook, "archive_evidence", return_value=evidence) as inspect, \
                 patch.object(hook, "Sources") as sources, \
                 patch.object(hook.subprocess, "run", return_value=response) as run, contextlib.redirect_stdout(io.StringIO()):
                sources.return_value.for_package.return_value = {"files": []}
                with self.assertRaisesRegex(RuntimeError, "security review blocked"):
                    hook.main()
                inspect.assert_called_once()
                payload = json.loads(run.call_args.kwargs["input"])
                self.assertEqual([p["package"]["name"] for p in payload["packages"]], ["new-package"])


if __name__ == "__main__":
    unittest.main()
