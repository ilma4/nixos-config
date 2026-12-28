#!/usr/bin/env python3
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "packages"
    / "pending-kernel"
    / "pending-kernel.py"
)
spec = importlib.util.spec_from_file_location("pending_kernel", SCRIPT)
pending_kernel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pending_kernel)

OLD_KERNEL = "/nix/store/aaa111-linux-6.12.34/bzImage"
NEW_KERNEL = "/nix/store/bbb222-linux-6.18.70/bzImage"


def make_generation(root, name, kernel=None, boot_json_kernel=None):
    generation = root / name
    generation.mkdir(parents=True)
    if boot_json_kernel is not None:
        (generation / "boot.json").write_text(
            json.dumps(
                {"org.nixos.bootspec.v1": {"kernel": boot_json_kernel}}
            )
        )
    if kernel is not None:
        os.symlink(kernel, generation / "kernel")
    return generation


def make_osrelease(root, release):
    path = root / "osrelease"
    path.write_text(f"{release}\n")
    return path


class PendingKernelTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pending-kernel-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def check(self, current, booted, osrelease):
        return pending_kernel.check(
            current_system=current,
            booted_system=booted,
            osrelease_path=osrelease,
        )

    def run_main(self, argv, current, booted, osrelease):
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(pending_kernel, "CURRENT_SYSTEM", current),
            patch.object(pending_kernel, "BOOTED_SYSTEM", booted),
            patch.object(pending_kernel, "OSRELEASE_PATH", osrelease),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = pending_kernel.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_kernel_version_from_path(self):
        cases = {
            OLD_KERNEL: "6.12.34",
            NEW_KERNEL: "6.18.70",
            "/nix/store/ccc333-linux-6.18.70-modules": "6.18.70",
            "/nix/store/ddd444-initrd-linux-6.12.34/initrd": "6.12.34",
            "/nix/store/eee555-linux-6.12.27-nixos_1/bzImage": "6.12.27-nixos_1",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(
                    pending_kernel.kernel_version_from_path(path), expected
                )
        self.assertIsNone(
            pending_kernel.kernel_version_from_path("/nix/store/fff666-foo/baz")
        )
        self.assertIsNone(pending_kernel.kernel_version_from_path(None))

    def test_up_to_date_when_booted_and_current_kernel_match(self):
        # A rebuild that did not change the kernel (same store path) must
        # not report a pending upgrade.
        current = make_generation(
            self.root, "current", boot_json_kernel=NEW_KERNEL
        )
        booted = make_generation(self.root, "booted", boot_json_kernel=NEW_KERNEL)
        status = self.check(current, booted, make_osrelease(self.root, "6.18.70"))
        self.assertFalse(status.pending)
        self.assertEqual(status.next_version, "6.18.70")

    def test_pending_when_current_kernel_differs_from_booted(self):
        current = make_generation(
            self.root, "current", boot_json_kernel=NEW_KERNEL
        )
        booted = make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL)
        status = self.check(current, booted, make_osrelease(self.root, "6.12.34"))
        self.assertTrue(status.pending)
        self.assertEqual(status.running_version, "6.12.34")
        self.assertEqual(status.next_version, "6.18.70")

    def test_pending_when_same_version_but_different_kernel_build(self):
        current = make_generation(
            self.root, "current", boot_json_kernel="/nix/store/xxx-linux-6.18.70/bzImage"
        )
        booted = make_generation(
            self.root, "booted", boot_json_kernel="/nix/store/yyy-linux-6.18.70/bzImage"
        )
        status = self.check(current, booted, make_osrelease(self.root, "6.18.70"))
        self.assertTrue(status.pending)

    def test_falls_back_to_version_when_no_booted_system(self):
        current = make_generation(
            self.root, "current", boot_json_kernel=NEW_KERNEL
        )
        status = self.check(
            current, self.root / "missing", make_osrelease(self.root, "6.12.34")
        )
        self.assertTrue(status.pending)
        status = self.check(
            current, self.root / "missing", make_osrelease(self.root, "6.18.70")
        )
        self.assertFalse(status.pending)

    def test_boot_json_preferred_over_kernel_symlink(self):
        current = make_generation(
            self.root,
            "current",
            kernel=OLD_KERNEL,
            boot_json_kernel=NEW_KERNEL,
        )
        booted = make_generation(self.root, "booted", boot_json_kernel=NEW_KERNEL)
        status = self.check(current, booted, make_osrelease(self.root, "6.18.70"))
        self.assertFalse(status.pending)

    def test_kernel_modules_symlink_fallback(self):
        current = make_generation(
            self.root, "current", kernel="/nix/store/xxx-linux-6.18.70-modules"
        )
        status = self.check(
            current, self.root / "missing", make_osrelease(self.root, "6.12.34")
        )
        self.assertTrue(status.pending)
        self.assertEqual(status.next_version, "6.18.70")

    def test_unknown_when_current_system_missing(self):
        status = self.check(
            self.root / "missing",
            self.root / "also-missing",
            make_osrelease(self.root, "6.12.34"),
        )
        self.assertIsNone(status.pending)

    def test_waybar_payload(self):
        pending = pending_kernel.KernelStatus(
            True, "6.12.34", "6.18.70", Path(OLD_KERNEL), Path(NEW_KERNEL)
        )
        payload = json.loads(pending_kernel.waybar_json(pending))
        self.assertIn("Reboot", payload["text"])
        self.assertIn("6.18.70", payload["text"])
        self.assertEqual(payload["class"], "pending")

        up_to_date = pending_kernel.KernelStatus(
            False, "6.18.70", "6.18.70", Path(NEW_KERNEL), Path(NEW_KERNEL)
        )
        payload = json.loads(pending_kernel.waybar_json(up_to_date))
        self.assertEqual(payload["text"], "")
        self.assertEqual(payload["class"], "up-to-date")

        unknown = pending_kernel.KernelStatus(None, "6.18.70", None, None, None)
        payload = json.loads(pending_kernel.waybar_json(unknown))
        self.assertEqual(payload["text"], "")
        self.assertEqual(payload["class"], "unknown")

    def test_main_check_exit_codes(self):
        current = make_generation(
            self.root, "current", boot_json_kernel=NEW_KERNEL
        )
        booted = make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL)
        code, stdout, _ = self.run_main(
            [], current, booted, make_osrelease(self.root, "6.12.34")
        )
        self.assertEqual(code, 1)
        self.assertIn("6.12.34", stdout)
        self.assertIn("6.18.70", stdout)

        code, stdout, _ = self.run_main(
            ["--json"], current, booted, make_osrelease(self.root, "6.12.34")
        )
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(stdout)["pending"])

        code, _, _ = self.run_main(
            [], current, current, make_osrelease(self.root, "6.18.70")
        )
        self.assertEqual(code, 0)

        code, _, _ = self.run_main(
            [], self.root / "missing", self.root / "missing", make_osrelease(self.root, "6.18.70")
        )
        self.assertEqual(code, 2)

    def test_main_waybar_always_exits_zero(self):
        current = make_generation(
            self.root, "current", boot_json_kernel=NEW_KERNEL
        )
        booted = make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL)
        code, stdout, _ = self.run_main(
            ["--waybar"], current, booted, make_osrelease(self.root, "6.12.34")
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["class"], "pending")

    def test_reboot_if_pending_does_not_reboot_when_up_to_date(self):
        with patch.object(pending_kernel.subprocess, "run") as run:
            code, stdout, _ = self.run_main(
                ["reboot-if-pending"],
                make_generation(self.root, "current", boot_json_kernel=NEW_KERNEL),
                make_generation(self.root, "booted", boot_json_kernel=NEW_KERNEL),
                make_osrelease(self.root, "6.18.70"),
            )
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertIn("not rebooting", stdout)

    def test_reboot_if_pending_reboots_only_when_pending(self):
        with patch.object(pending_kernel.subprocess, "run") as run:
            code, _, _ = self.run_main(
                ["reboot-if-pending"],
                make_generation(self.root, "current", boot_json_kernel=NEW_KERNEL),
                make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL),
                make_osrelease(self.root, "6.12.34"),
            )
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-1], "reboot")

    def test_reboot_if_pending_dry_run(self):
        with patch.object(pending_kernel.subprocess, "run") as run:
            code, stdout, _ = self.run_main(
                ["reboot-if-pending", "--dry-run"],
                make_generation(self.root, "current", boot_json_kernel=NEW_KERNEL),
                make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL),
                make_osrelease(self.root, "6.12.34"),
            )
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertIn("would reboot", stdout)

    def test_reboot_if_pending_never_reboots_on_unknown_or_missing_systemctl(self):
        with patch.object(pending_kernel.subprocess, "run") as run:
            code, _, _ = self.run_main(
                ["reboot-if-pending"],
                self.root / "missing",
                self.root / "missing",
                make_osrelease(self.root, "6.12.34"),
            )
        self.assertEqual(code, 2)
        run.assert_not_called()

        with (
            patch.object(pending_kernel.subprocess, "run") as run,
            patch.object(pending_kernel.shutil, "which", return_value=None),
        ):
            code, _, _ = self.run_main(
                ["reboot-if-pending"],
                make_generation(self.root, "current", boot_json_kernel=NEW_KERNEL),
                make_generation(self.root, "booted", boot_json_kernel=OLD_KERNEL),
                make_osrelease(self.root, "6.12.34"),
            )
        self.assertEqual(code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
