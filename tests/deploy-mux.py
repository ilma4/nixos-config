#!/usr/bin/env python3
"""Exercise the process dashboard with local, disposable workers only."""

import errno
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import Mock, patch


UTILS = Path(__file__).resolve().parents[1] / "utils"
sys.path.insert(0, str(UTILS))
import deploy_mux

DRIVER = """
import json, sys
from deploy_mux import multiplex
commands, deps = json.loads(sys.argv[1])
print(json.dumps(multiplex(commands, deps, [])))
"""


def driver(commands, deps):
    return [sys.executable, "-c", DRIVER, json.dumps([commands, deps])]


class DashboardTest(unittest.TestCase):
    def test_parallel_prerequisites_and_failure_isolation(self):
        # A sequential scheduler deadlocks at the rendezvous.
        rendezvous = """
import sys, time
from pathlib import Path
ours, theirs = map(Path, sys.argv[1:])
ours.touch()
for _ in range(150):
    if theirs.exists(): break
    time.sleep(.02)
else: sys.exit(1)
"""
        with tempfile.TemporaryDirectory() as tmp:
            a, b = [str(Path(tmp) / name) for name in "ab"]
            python = [sys.executable, "-c"]
            commands = {
                "first": [*python, rendezvous, a, b], "second": [*python, rendezvous, b, a],
                "fail": [*python, "raise SystemExit(1)"], "dependent": [*python, "pass"],
                "last": [*python, "pass"], "offline": [*python, f"raise SystemExit({deploy_mux.WORKER_UNAVAILABLE})"],
                "after-offline": [*python, "raise SystemExit('should not be started')"],
                "drift": [*python, f"raise SystemExit({deploy_mux.WORKER_PENDING})"],
            }
            deps = {"first": [], "second": [], "fail": ["first"], "dependent": ["fail"], "last": ["second"],
                    "offline": [], "after-offline": ["offline"], "drift": []}
            result = subprocess.run(driver(commands, deps), cwd=UTILS, capture_output=True,
                                    check=True, text=True, timeout=10)
            self.assertEqual(json.loads(result.stdout.splitlines()[-1]),
                             {"first": "completed", "second": "completed", "fail": "failed",
                              "dependent": "blocked", "last": "completed", "offline": "unavailable",
                              "after-offline": "blocked", "drift": "pending"})

    def test_overview_tiles_update_and_paginate_beside_left_tabs(self):
        panes = {name: deploy_mux.Pane([]) for name in ("local", "nas", "quicksilver")}
        deps = {"local": [], "nas": ["local"], "quicksilver": []}
        names = ["Overview", *panes]
        styles = {state: attr for attr, state in enumerate(deploy_mux.STATE_STYLE, start=1)}
        screen = Mock()
        screen.getmaxyx.return_value = (12, 60)  # Two tiles fit per page.
        with patch.object(deploy_mux, "Canvas") as canvas:
            view = canvas.return_value

            def draw(offset):
                return deploy_mux.draw(screen, names, panes, deps, [], 0, False, offset, styles, 6)

            panes["local"].state, panes["local"].started = "running", 1
            panes["quicksilver"].state = "unavailable"
            _, step, offset = draw(0)
            self.assertEqual((step, offset), (2, 0))
            self.assertTrue(any("1/3 finished" in args[2] for args, _ in view.put.call_args_list))
            # First column is navigation; the tiles are framed further right.
            view.put.assert_any_call(2, 1, "> # Overview   ", 15, styles["running"] | deploy_mux.curses.A_REVERSE)
            frames = [(args[1], args[-2], args[-1]) for args, _ in view.frame.call_args_list]
            self.assertIn((0, "Jobs", styles["running"]), frames)
            self.assertTrue(any(x > 0 and title == "local" and style == styles["running"] for x, title, style in frames))
            self.assertNotIn("quicksilver", [title for _, title, _ in frames])
            self.assertTrue(any("Waiting for local" in args[2] for args, _ in view.put.call_args_list))

            view.reset_mock()
            panes["local"].state, panes["local"].ended = "completed", 5
            draw(0)
            self.assertTrue(any("2/3 finished" in args[2] for args, _ in view.put.call_args_list))
            self.assertTrue(any("Success  0:04" in args[2] and args[-1] == styles["completed"]
                                for args, _ in view.put.call_args_list))

            view.reset_mock()
            _, _, offset = draw(step)
            self.assertEqual(offset, step)
            self.assertTrue(any("Unavailable" in args[2] and args[-1] == styles["unavailable"]
                                for args, _ in view.put.call_args_list))

    def test_vim_keys_navigate_but_are_passed_through_to_password_prompt(self):
        commands = {"login": [sys.executable, "-c",
                              "import getpass; assert getpass.getpass() == 'jk-secret'"]}
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        try:
            termios.tcsetwinsize(slave, (24, 100))
            proc = subprocess.Popen(driver(commands, {"login": []}), cwd=UTILS,
                                    env=dict(os.environ, TERM="xterm-256color"), stdin=slave,
                                    stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        transcript = bytearray()

        def wait_for(needle):
            deadline = time.monotonic() + 5
            while needle not in transcript and time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 8192)
                    except OSError as error:
                        if error.errno == errno.EIO:
                            break
                        raise
                    transcript.extend(chunk)
            self.assertIn(needle, transcript)

        try:
            wait_for(b"INPUT?")
            os.write(master, b"j")
            wait_for(b"Password:")
            os.write(master, b"jk-secret\r")
            wait_for(b"Finished")
            self.assertNotIn(b"jk-secret", transcript)
            transcript.clear()
            os.write(master, b"k")
            wait_for(b"Overview")
            os.write(master, b"\r")
            wait_for(b'{"login": "completed"}')
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            proc.kill()
            proc.wait()

    def test_tailscale_login_has_a_browser_hint_instead_of_a_text_prompt(self):
        pane = deploy_mux.Pane([])
        pane.state = "running"
        with patch.object(deploy_mux.os, "read", side_effect=[
            b"# Tailscale SSH requires an additional check.\r\n"
            b"# To authenticate, visit: https://login.tailscale.com/a/test\r\n",
            b"Switching host\r\n",
        ]):
            pane.drain()
            self.assertEqual(list(deploy_mux.overview_tiles({"quicksilver": pane}, {"quicksilver": []}, [], 0)),
                             [("quicksilver", "auth", "Tailscale login", "Open URL in job log")])
            self.assertFalse(pane.attention)
            pane.drain()
        self.assertEqual(pane.label(0)[0], "running")


if __name__ == "__main__":
    unittest.main()
