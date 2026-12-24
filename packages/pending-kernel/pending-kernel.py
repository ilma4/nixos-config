#!/usr/bin/env python3
"""Report whether a NixOS reboot would switch to a different kernel.

A pending kernel upgrade exists when the kernel of the next boot differs
from the kernel that is running now. The next boot is identified by
``/run/current-system`` (the generation installed by the last
``nixos-rebuild switch``); the running kernel is identified by
``/run/booted-system`` (the generation that was booted). Both are readable
by unprivileged users, unlike ``/boot`` and ``bootctl``. The kernel of a
generation is read from its ``boot.json`` (``org.nixos.bootspec.v1.kernel``),
falling back to the ``kernel`` / ``kernel-modules`` symlinks.

This assumes systemd-boot boots the current system by default, which is
NixOS' default behaviour. If the default boot entry was changed manually,
the reported "next" kernel may differ from what actually boots.

Exit codes for ``check`` (the default): 0 = up to date, 1 = pending kernel
upgrade, 2 = status unknown. ``reboot-if-pending`` never reboots when the
status is unknown.
"""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

CURRENT_SYSTEM = Path("/run/current-system")
BOOTED_SYSTEM = Path("/run/booted-system")
OSRELEASE_PATH = Path("/proc/sys/kernel/osrelease")

# Kernel store paths look like ...-linux-<version>/bzImage,
# ...-linux-<version>-modules, or ...-initrd-linux-<version>/initrd.
_KERNEL_PATH_RE = re.compile(r"-linux-([^/]+?)(?:-modules)?(?=/|$)")


class PendingKernelError(RuntimeError):
    """The pending-kernel status could not be acted on safely."""


@dataclass(frozen=True)
class KernelInfo:
    version: str | None
    path: Path | None


@dataclass(frozen=True)
class KernelStatus:
    # None means the status is unknown; never treat it as "no upgrade".
    pending: bool | None
    running_version: str | None
    next_version: str | None
    running_kernel: Path | None
    next_kernel: Path | None


def kernel_version_from_path(path):
    """Extract the kernel version from a Nix store path, or None."""
    if path is None:
        return None
    match = _KERNEL_PATH_RE.search(str(path))
    return match.group(1) if match else None


def _read_symlink_target(link):
    try:
        target = os.readlink(link)
    except OSError:
        return None
    return Path(target) if target.startswith("/") else link.parent / target


def _kernel_from_boot_json(generation):
    try:
        spec = json.loads((generation / "boot.json").read_text())[
            "org.nixos.bootspec.v1"
        ]
        kernel = spec.get("kernel")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return KernelInfo(None, None)
    if not isinstance(kernel, str) or not kernel:
        return KernelInfo(None, None)
    path = Path(kernel)
    return KernelInfo(kernel_version_from_path(path), path)


def _kernel_from_symlink(generation, name):
    target = _read_symlink_target(generation / name)
    if target is None:
        return KernelInfo(None, None)
    return KernelInfo(kernel_version_from_path(target), target)


def kernel_for_generation(generation):
    """Return the kernel a NixOS generation would boot, if discoverable."""
    info = _kernel_from_boot_json(generation)
    if info.path is not None:
        return info
    for name in ("kernel", "kernel-modules"):
        info = _kernel_from_symlink(generation, name)
        if info.path is not None:
            return info
    return KernelInfo(None, None)


def running_kernel_release(osrelease_path=None):
    """Return the running kernel release (``uname -r``), or None."""
    path = osrelease_path if osrelease_path is not None else OSRELEASE_PATH
    try:
        value = path.read_text().strip()
    except OSError:
        value = platform.release().strip()
    return value or None


def _kernel_store_dir(path):
    # A kernel image lives inside the linux-<version> store path, while
    # kernel-modules is the store path itself.
    return path.parent if path.name in {"bzImage", "vmlinuz"} else path


def check(current_system=None, booted_system=None, osrelease_path=None):
    """Compare the running kernel with the kernel of the next boot."""
    current_system = (
        Path(current_system) if current_system is not None else CURRENT_SYSTEM
    )
    booted_system = Path(booted_system) if booted_system is not None else BOOTED_SYSTEM
    running = running_kernel_release(osrelease_path)
    nxt = kernel_for_generation(current_system)
    booted = (
        kernel_for_generation(booted_system)
        if booted_system.exists()
        else KernelInfo(None, None)
    )
    if nxt.path is not None and booted.path is not None:
        # Exact kernel-image comparison: the same store path is the same
        # kernel, even if version strings would parse differently.
        pending = _kernel_store_dir(nxt.path) != _kernel_store_dir(booted.path)
    elif nxt.version is not None and running is not None:
        pending = nxt.version != running
    else:
        pending = None
    return KernelStatus(
        pending=pending,
        running_version=running,
        next_version=nxt.version,
        running_kernel=booted.path,
        next_kernel=nxt.path,
    )


def status_as_dict(status):
    return {
        "pending": status.pending,
        "running_version": status.running_version,
        "next_version": status.next_version,
        "running_kernel_path": (
            str(status.running_kernel) if status.running_kernel else None
        ),
        "next_kernel_path": str(status.next_kernel) if status.next_kernel else None,
    }


def describe(status):
    if status.pending is True:
        return (
            f"Pending kernel upgrade: {status.running_version or 'unknown'} "
            f"(running) -> {status.next_version or 'unknown'} (next boot)"
        )
    if status.pending is False:
        return f"Kernel up to date: {status.next_version or status.running_version}"
    return "Kernel status unknown"


def waybar_json(status):
    """Return a Waybar custom-module payload; empty text hides the tile."""
    if status.pending is True:
        if status.next_version:
            text = f"⟳ Reboot: kernel {status.next_version}"
        else:
            text = "⟳ Reboot: kernel update"
        if status.running_version and status.next_version:
            tooltip = (
                f"Kernel {status.running_version} is running, but "
                f"{status.next_version} will boot next. Click to reboot."
            )
        else:
            tooltip = "A newer kernel is installed. Click to reboot."
        return json.dumps({"text": text, "tooltip": tooltip, "class": "pending"})
    if status.pending is False:
        version = status.next_version or status.running_version
        return json.dumps(
            {
                "text": "",
                "tooltip": f"Kernel up to date: {version}" if version else "Kernel up to date",
                "class": "up-to-date",
            }
        )
    return json.dumps(
        {"text": "", "tooltip": "Kernel status unknown", "class": "unknown"}
    )


def reboot():
    """Reboot via systemd, raising PendingKernelError when impossible."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        raise PendingKernelError("systemctl not found in PATH; cannot reboot")
    subprocess.run([systemctl, "reboot"], check=True)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Check whether a NixOS reboot would switch kernels."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="check",
        choices=["check", "reboot-if-pending"],
        help="check (default) reports the status; reboot-if-pending reboots "
        "only when a different kernel would boot",
    )
    parser.add_argument(
        "--waybar", action="store_true", help="print a Waybar JSON payload"
    )
    parser.add_argument(
        "--json", dest="as_json", action="store_true", help="print a JSON payload"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with reboot-if-pending, report instead of rebooting",
    )
    return parser


def _check_exit_code(status):
    if status.pending is True:
        return 1
    if status.pending is False:
        return 0
    return 2


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "reboot-if-pending" and (args.waybar or args.as_json):
        parser.error("--waybar/--json are only valid with check")
    if args.command == "check" and args.dry_run:
        parser.error("--dry-run is only valid with reboot-if-pending")

    try:
        status = check()
    except Exception as error:  # check() guards its inputs; stay fail-safe.
        if args.waybar:
            print(
                json.dumps(
                    {
                        "text": "",
                        "tooltip": f"Kernel status unknown: {error}",
                        "class": "unknown",
                    }
                )
            )
            return 0
        print(f"pending-kernel: {error}", file=sys.stderr)
        return 2

    if args.command == "reboot-if-pending":
        if status.pending is not True:
            if status.pending is None:
                print(
                    "pending-kernel: kernel status unknown; not rebooting",
                    file=sys.stderr,
                )
                return 2
            print(f"pending-kernel: {describe(status)}; not rebooting")
            return 0
        if args.dry_run:
            print(f"pending-kernel: {describe(status)}; would reboot (dry run)")
            return 0
        print(f"pending-kernel: {describe(status)}; rebooting", flush=True)
        try:
            reboot()
        except (PendingKernelError, subprocess.SubprocessError, OSError) as error:
            print(f"pending-kernel: {error}", file=sys.stderr)
            return 2
        return 0

    if args.waybar:
        print(waybar_json(status))
        return 0
    if args.as_json:
        print(json.dumps(status_as_dict(status)))
    else:
        print(describe(status))
    return _check_exit_code(status)


if __name__ == "__main__":
    sys.exit(main())
