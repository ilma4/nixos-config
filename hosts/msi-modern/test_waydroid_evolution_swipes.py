"""Tests for waydroid-evolution-swipes.py.

`waydroid`, `adb` and `swaymsg` are replaced by stub executables that log
every invocation, so no Waydroid container or Sway session is needed.
Run from the repo root:

    python3 -m unittest discover -s hosts/msi-modern -p 'test_*.py'
"""

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("waydroid-evolution-swipes.py")

WAYDROID_STUB = r"""#!/usr/bin/env python3
import json, os, sys

with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(["waydroid"] + sys.argv[1:]) + "\n")
if sys.argv[1:] == ["status"]:
    print("Session:\tRUNNING")
    print("Container:\tRUNNING")
    print("IP address:\t192.168.240.99")
else:
    sys.exit(1)
"""

ADB_STUB = r"""#!/usr/bin/env python3
import json, os, sys

def log(entry):
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps(entry) + "\n")

args = sys.argv[1:]
log(["adb"] + args)
marker = os.environ["STUB_CONNECTED"]
if args and args[0] == "connect":
    fail = os.environ.get("STUB_FAIL_CONNECT")
    if fail and os.path.exists(fail):
        print(f"failed to connect to '{args[1]}': No route to host")
    else:
        open(marker, "a").close()
        print(f"connected to {args[1]}")
    sys.exit(0)
if not os.path.exists(marker):
    serial = args[1] if len(args) > 1 else "unknown"
    print(f"adb: device '{serial}' not found", file=sys.stderr)
    sys.exit(1)
if args[-1:] == ["get-state"]:
    print("device")
elif args[3:] == ["wm size"]:
    print(os.environ.get("STUB_WM_SIZE", "Physical size: 1920x1080"))
elif args[2:4] == ["shell", "sh"]:
    for line in sys.stdin:
        line = line.rstrip("\n")
        log(["shell", line])
        if not os.path.exists(marker):
            sys.exit(1)
        status = 0
        if "cmd input" in line or "input touchscreen" in line:
            flag = os.environ.get("STUB_FAIL_NEXT_TOUCH")
            if flag and os.path.exists(flag):
                os.unlink(flag)
                status = 1
        sys.stdout.write(f"__waydroid_swipes_done__{status}\n")
        sys.stdout.flush()
else:
    sys.exit(1)
"""

SWAYMSG_STUB = r"""#!/usr/bin/env python3
import json, os, sys

with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(["swaymsg"] + sys.argv[1:]) + "\n")
print("{}")
"""


def load_module():
    spec = importlib.util.spec_from_file_location(
        "waydroid_evolution_swipes", MODULE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SwipesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.log_path = root / "invocations.jsonl"
        self.fail_flag = root / "fail-next-touch"
        self.connected_marker = root / "adb-connected"
        self.fail_connect_flag = root / "fail-connect"
        self.connected_marker.touch()
        for name, source in (
            ("waydroid", WAYDROID_STUB),
            ("adb", ADB_STUB),
            ("swaymsg", SWAYMSG_STUB),
        ):
            stub = root / name
            stub.write_text(source)
            stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self._old_environ = dict(os.environ)
        os.environ.update(
            {
                "PATH": f"{root}:{os.environ['PATH']}",
                "STUB_LOG": str(self.log_path),
                "STUB_FAIL_NEXT_TOUCH": str(self.fail_flag),
                "STUB_CONNECTED": str(self.connected_marker),
                "STUB_FAIL_CONNECT": str(self.fail_connect_flag),
            }
        )
        self.addCleanup(lambda: os.environ.clear() or os.environ.update(self._old_environ))
        self.swipes = load_module()
        self.swipes._invalidate()

    def tearDown(self):
        self.swipes._invalidate()
        if self.log_path.exists():
            self.log_path.unlink()

    def calls(self):
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text().splitlines()
            if line.strip()
        ]

    def shell_commands(self):
        return [c[1] for c in self.calls() if c[0] == "shell"]

    def touch_scripts(self):
        return [cmd for cmd in self.shell_commands() if "cmd input" in cmd]

    def test_shield_up_and_down_directions(self):
        self.swipes.send_touch("w")
        self.swipes.send_touch("s")
        self.swipes.send_touch("Up")
        self.swipes.send_touch("Down")
        scripts = self.touch_scripts()
        self.assertEqual(len(scripts), 4)
        # Finger swipes down (top -> bottom) to raise the shield / go into
        # cover, and up (bottom -> top) to lower it / stand up.
        # w / Down arrow lower the shield (swipe up): 810 -> 270.
        self.assertIn("cmd input touchscreen swipe 960 810 960 270 1", scripts[0])
        self.assertIn("cmd input touchscreen swipe 960 810 960 270 1", scripts[3])
        # s / Up arrow raise the shield (swipe down): 270 -> 810.
        self.assertIn("cmd input touchscreen swipe 960 270 960 810 1", scripts[1])
        self.assertIn("cmd input touchscreen swipe 960 270 960 810 1", scripts[2])

    def test_wasd_matches_arrow_keys(self):
        for wasd, arrow in (("w", "Down"), ("s", "Up"), ("a", "Left"), ("d", "Right")):
            self.swipes.send_touch(wasd)
            self.swipes.send_touch(arrow)
        scripts = self.touch_scripts()
        for i in range(0, len(scripts), 2):
            self.assertEqual(scripts[i], scripts[i + 1])

    def test_a_and_d_target_left_and_right(self):
        self.swipes.send_touch("a")
        self.swipes.send_touch("d")
        scripts = self.touch_scripts()
        self.assertIn("cmd input touchscreen swipe 1440 540 480 540 1", scripts[0])
        self.assertIn("cmd input touchscreen swipe 480 540 1440 540 1", scripts[1])

    def test_first_press_discovers_once_then_reuses_cache(self):
        self.swipes.send_touch("w")
        first = self.calls()
        self.assertEqual([c[0] for c in first].count("waydroid"), 1)
        self.assertIn(["adb", "-s", "192.168.240.99:5555", "get-state"], first)
        self.assertIn(["adb", "-s", "192.168.240.99:5555", "shell", "wm size"], first)
        self.assertIn(["adb", "-s", "192.168.240.99:5555", "shell", "sh"], first)
        self.assertEqual(len(self.touch_scripts()), 1)

        before = len(self.calls())
        self.swipes.send_touch("d")
        second = self.calls()[before:]
        # Fast path: no new adb/waydroid/swaymsg process, just one command
        # sent to the already-open Android shell (no status/get-state/wm
        # size, and no Sway focus re-check).
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0][0], "shell")
        self.assertIn("cmd input touchscreen swipe 480 540 1440 540 1", second[0][1])
        self.assertNotIn("swaymsg", [c[0] for c in self.calls()])
        self.assertNotIn("waydroid", [c[0] for c in second])

    def test_fast_path_keeps_android_foreground_guard(self):
        self.swipes.send_touch("s")
        script = self.touch_scripts()[0]
        self.assertIn(
            "dumpsys window displays | grep 'mCurrentFocus=.* "
            "com\\.my\\.evolution\\.android/' >/dev/null || exit 0",
            script,
        )

    def test_reload_and_fast_reload_taps(self):
        self.swipes.send_touch("r")
        self.swipes.send_touch("space")
        scripts = self.touch_scripts()
        # r taps the equipped weapon panel (bottom-right).
        self.assertIn("cmd input touchscreen tap 1864 1034", scripts[0])
        # space taps the reload-bar indicator in both poses (crouched and
        # standing) so it works regardless of the current pose.
        self.assertIn("cmd input touchscreen tap 912 692", scripts[1])
        self.assertIn("cmd input touchscreen tap 866 639", scripts[1])

    def test_override_size_wins(self):
        os.environ["STUB_WM_SIZE"] = (
            "Physical size: 1920x1080\nOverride size: 1280x720"
        )
        self.swipes.send_touch("w")
        self.assertIn(
            "cmd input touchscreen swipe 640 540 640 180 1",
            self.touch_scripts()[0],
        )

    def test_failed_touch_invalidates_cache_and_retries_once(self):
        self.fail_flag.touch()
        self.swipes.send_touch("w")
        self.assertEqual(len(self.touch_scripts()), 2)
        self.assertEqual([c[0] for c in self.calls()].count("waydroid"), 2)
        self.assertIn(
            "cmd input touchscreen swipe 960 810 960 270 1",
            self.touch_scripts()[1],
        )

    def test_failed_connect_is_retried_on_next_press(self):
        # Simulate the container having no network yet when the game gains
        # focus: adb connect fails (while still exiting 0) and the device
        # never becomes available.
        self.connected_marker.unlink()
        self.fail_connect_flag.touch()
        self.swipes.send_touch("w")
        self.swipes.send_touch("w")
        self.assertEqual(self.touch_scripts(), [])
        connects = [c for c in self.calls() if c[:2] == ["adb", "connect"]]
        # A failed connect must not poison the cache: each press retries.
        self.assertEqual(len(connects), 2)
        self.assertEqual([c[0] for c in self.calls()].count("waydroid"), 2)

        # Once the container network is up, the next press connects and
        # sends the swipe.
        self.fail_connect_flag.unlink()
        self.swipes.send_touch("w")
        scripts = self.touch_scripts()
        self.assertEqual(len(scripts), 1)
        self.assertIn("cmd input touchscreen swipe 960 810 960 270 1", scripts[0])

    def test_adb_shell_failure_reconnects(self):
        # Cached state from a previous session can be stale after the
        # container restarts; the first shell failure invalidates it and
        # reconnects within the same press.
        self.swipes.send_touch("w")
        self.connected_marker.unlink()
        self.swipes.send_touch("w")
        # First press: 1 swipe; second press: 1 failed attempt + 1 retry.
        self.assertEqual(len(self.touch_scripts()), 3)
        connects = [c for c in self.calls() if c[:2] == ["adb", "connect"]]
        self.assertEqual(len(connects), 1)

    def test_swipe_duration_is_fast(self):
        self.assertEqual(self.swipes.SWIPE_DURATION_MS, 1)


if __name__ == "__main__":
    unittest.main()
