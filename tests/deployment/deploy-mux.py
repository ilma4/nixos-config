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


UTILS = Path(__file__).resolve().parents[2] / "utils" / "lib" / "deploy-all"
sys.path.insert(0, str(UTILS))
import deploy_mux

DRIVER = """
import json, sys
from deploy_mux import multiplex
commands, deps, plain = json.loads(sys.argv[1])
print(json.dumps(multiplex(commands, deps, [], plain=plain)))
"""


def driver(commands, deps, *, plain=False):
    return [sys.executable, "-c", DRIVER, json.dumps([commands, deps, plain])]


def click(master, y, x):
    # xterm SGR reports use one-based coordinates.
    point = f"{x + 1};{y + 1}"
    os.write(master, f"\x1b[<0;{point}M\x1b[<0;{point}m".encode())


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
                return deploy_mux.draw(screen, names, panes, deps, [], 0, None, offset, styles, 6)

            panes["local"].state, panes["local"].started = "running", 1
            panes["quicksilver"].state = "unavailable"
            _, step, offset, targets = draw(0)
            self.assertEqual((step, offset), (2, 0))
            self.assertEqual([target.tab for target in targets if target.x > 1], ["local", "nas"])
            self.assertTrue(any("1/3 finished" in args[2] for args, _ in view.put.call_args_list))
            # First column is navigation; the tiles are framed further right.
            view.put.assert_any_call(2, 1, "> # Overview".ljust(18), 18,
                                     styles["running"] | deploy_mux.curses.A_REVERSE)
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
            _, _, offset, targets = draw(step)
            self.assertEqual(offset, step)
            self.assertEqual([target.tab for target in targets if target.x > 1], ["quicksilver"])
            self.assertTrue(any("Unavailable" in args[2] and args[-1] == styles["unavailable"]
                                for args, _ in view.put.call_args_list))

    def test_grouped_jobs_share_a_tile_and_have_individual_tabs(self):
        cleanup = "bc250-keys-remove-extra"
        panes = {name: deploy_mux.Pane([]) for name in ("bc250", "nas", "bc250-keys", cleanup)}
        deps = dict.fromkeys(panes, [])
        groups = {"bc250": ("bc250", "config"), "bc250-keys": ("bc250", "deploy keys"),
                  cleanup: ("bc250", "remove extra"),
                  "recovery": ("bc250", "recovery")}
        history = [("recovery", "skipped", "not approved")]
        styles = dict.fromkeys(deploy_mux.STATE_STYLE, 0)
        screen = Mock()
        screen.getmaxyx.return_value = (10, 60)  # Only one tile fits; all four members fit in it.
        with patch.object(deploy_mux, "Canvas") as canvas:
            _, step, _, targets = deploy_mux.draw(
                screen, ["Overview", "bc250", "bc250-keys", cleanup, "nas"], panes, deps, history,
                0, None, 0, styles, 0, groups
            )
        self.assertEqual(step, 1)
        tabs = [target.tab for target in targets if target.x == 1]
        self.assertEqual(tabs, ["Overview", "bc250", "bc250-keys", cleanup, "nas"])
        self.assertEqual([target.tab for target in targets if target.x > 1], ["bc250", "bc250-keys", cleanup])
        self.assertTrue(any("recovery" in args[2] for args, _ in canvas.return_value.put.call_args_list))

    def start_dashboard(self, name, command, env=None, *, plain=False):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        try:
            termios.tcsetwinsize(slave, (24, 100))
            proc = subprocess.Popen(driver({name: command}, {name: []}, plain=plain), cwd=UTILS,
                                    env={**os.environ, "TERM": "xterm-256color", **(env or {})}, stdin=slave,
                                    stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        transcript = bytearray()

        def wait_for(needle, timeout=5):
            deadline = time.monotonic() + timeout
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

        return master, transcript, wait_for

    def test_explicit_plain_mode_with_terminal_streams(self):
        code = "import sys; assert not sys.stdin.isatty(); assert sys.stdin.read() == ''; print('worker log', end='')"
        _, transcript, wait_for = self.start_dashboard("check", [sys.executable, "-c", code], plain=True)
        wait_for(b'{"check": "completed"}')
        self.assertIn(b"[check] worker log", transcript)
        self.assertIn(b"check: running", transcript)
        self.assertNotIn(b"\x1b", transcript)

    def fake_opener(self, directory):
        opened = directory / "opened"
        opener = directory / ("open" if sys.platform == "darwin" else "xdg-open")
        opener.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                          f"Path({str(opened)!r}).write_text(sys.argv[1])\n")
        opener.chmod(0o700)
        return opened, {"PATH": str(directory) + os.pathsep + os.environ.get("PATH", "")}

    def test_finished_overview_returns_immediately_for_expected_results(self):
        for state, code in (("completed", 0), ("pending", deploy_mux.WORKER_PENDING),
                            ("unavailable", deploy_mux.WORKER_UNAVAILABLE)):
            with self.subTest(state=state):
                _, transcript, wait_for = self.start_dashboard(
                    "check", [sys.executable, "-c", f"raise SystemExit({code})"]
                )
                wait_for(json.dumps({"check": state}).encode(), timeout=3)
                self.assertNotIn(b"continuing in", transcript)

    def test_failed_overview_counts_down_and_exits_without_input(self):
        started = time.monotonic()
        _, _, wait_for = self.start_dashboard(
            "check", [sys.executable, "-c", "raise SystemExit(1)"]
        )
        wait_for(b"continuing in 5s")
        wait_for(b'{"check": "failed"}', timeout=7)
        self.assertGreaterEqual(time.monotonic() - started, 5)

    def test_vim_keys_navigate_but_are_passed_through_to_password_prompt(self):
        master, transcript, wait_for = self.start_dashboard(
            "login", [sys.executable, "-c", "import getpass; assert getpass.getpass() == 'jk-secret'"]
        )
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

    def test_no_input_pane_never_shows_input_from_prompt_like_output(self):
        pane = deploy_mux.Pane([], expects_input=False)
        pane.state = "running"
        with patch.object(deploy_mux.os, "read", side_effect=[
            b"Password: ", b"Continue? \r\n",
        ]):
            pane.drain()
            pane.drain()
        self.assertFalse(pane.attention)
        self.assertEqual(pane.label(0)[0], "running")
        # The same output still flags a pane that may prompt.
        promptable = deploy_mux.Pane([])
        promptable.state = "running"
        with patch.object(deploy_mux.os, "read", return_value=b"Password: "):
            promptable.drain()
        self.assertTrue(promptable.attention)
        self.assertEqual(promptable.label(0)[0], "input")

    def test_local_dashboard_never_shows_input_icon(self):
        worker = "print('Password: ', flush=True)\nimport time; time.sleep(1)"
        _, transcript, wait_for = self.start_dashboard(
            "local:msi-modern", [sys.executable, "-c", worker])
        wait_for(b"Running")
        self.assertNotIn(b"INPUT?", bytes(transcript))
        wait_for(b'{"local:msi-modern": "completed"}', timeout=10)

    def test_tailscale_login_has_a_browser_hint_instead_of_a_text_prompt(self):
        pane = deploy_mux.Pane([])
        pane.state = "running"
        with patch.object(deploy_mux.os, "read", side_effect=[
            b"# Tailscale SSH requires an additional check.\r\n"
            b"# To authenticate, visit: https://login.tailscale.com/a/te",
            b"st\r\n",
            b"Switching host\r\n",
        ]):
            pane.drain()
            self.assertIsNone(pane.auth_url)
            pane.drain()
            self.assertEqual(pane.auth_url, "https://login.tailscale.com/a/test")
            self.assertEqual(list(deploy_mux.overview_tiles({"quicksilver": pane}, {"quicksilver": []}, [], 0)),
                             [("quicksilver", "auth", "Tailscale login", "Select tab, Enter")])
            self.assertFalse(pane.attention)
            pane.drain()
        self.assertEqual(pane.label(0)[0], "running")
        self.assertIsNone(pane.auth_url)

    def test_tailscale_enter_launches_only_from_the_login_tab(self):
        worker = """
import sys, time
from pathlib import Path
print('# To authenticate, visit: ' + sys.argv[1], flush=True)
for _ in range(250):
    if Path(sys.argv[2]).exists():
        break
    time.sleep(.02)
else:
    sys.exit(1)
"""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        opened, env = self.fake_opener(directory)
        url = "https://login.tailscale.com/a/test?one=1&two=2"
        master, _, wait_for = self.start_dashboard(
            "quicksilver", [sys.executable, "-c", worker, url, str(opened)], env=env
        )
        wait_for(b"Tailscale login")
        self.assertFalse(opened.exists())
        os.write(master, b"\rj")
        wait_for(b"open login")
        self.assertFalse(opened.exists())
        os.write(master, b"\r")
        wait_for(b"Finished")
        self.assertEqual(opened.read_text(), url)
        os.write(master, b"\r")
        wait_for(b'{"quicksilver": "completed"}')

    def test_dashboard_enter_lets_github_cli_open_its_own_login(self):
        worker = """
print('! First copy your one-time code: TEST-CODE')
print('Press Enter to open https://github.com/login/device in your browser... ', end='', flush=True)
assert input() == ''
"""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        opened, env = self.fake_opener(directory)
        master, _, wait_for = self.start_dashboard("github-keys", [sys.executable, "-c", worker], env=env)
        wait_for(b"GitHub login")
        os.write(master, b"j")
        wait_for(b"open login")
        os.write(master, b"\r")
        wait_for(b"Finished")
        self.assertFalse(opened.exists())
        os.write(master, b"\r")
        wait_for(b'{"github-keys": "completed"}')

    def test_mouse_opens_a_job_tile_then_its_wrapped_login_link(self):
        worker = """
import sys, time
from pathlib import Path
print('# To authenticate, visit: ' + sys.argv[1], flush=True)
for _ in range(250):
    if Path(sys.argv[2]).exists():
        break
    time.sleep(.02)
else:
    sys.exit(1)
"""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        opened, env = self.fake_opener(directory)
        url = "https://login.tailscale.com/a/" + "a" * 75
        master, transcript, wait_for = self.start_dashboard(
            "quicksilver", [sys.executable, "-c", worker, url, str(opened)], env=env
        )
        wait_for(b"Tailscale login")
        click(master, 3, 30)  # First Overview tile, to the right of the sidebar.
        wait_for(b"open login")
        transcript.clear()
        click(master, 2, 2)   # Overview in the sidebar.
        wait_for(b"Overview")
        transcript.clear()
        click(master, 3, 30)
        wait_for(b"open login")
        self.assertFalse(opened.exists())
        # Click the continuation of the URL on the following log row.
        click(master, 3, 30)
        wait_for(b"Finished")
        self.assertEqual(opened.read_text(), url)
        os.write(master, b"\r")
        wait_for(b'{"quicksilver": "completed"}')

    def test_mouse_click_github_login_lets_gh_open_browser(self):
        worker = """
print('! First copy your one-time code: TEST-CODE')
print('Press Enter to open https://github.com/login/device in your browser... ', end='', flush=True)
assert input() == ''
"""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        opened, env = self.fake_opener(directory)
        master, _, wait_for = self.start_dashboard("github-keys", [sys.executable, "-c", worker], env=env)
        wait_for(b"GitHub login")
        click(master, 3, 5)  # GitHub keys in the sidebar.
        wait_for(b"open login")
        click(master, 3, 49)  # The URL in gh's own prompt, after its prefix.
        wait_for(b"Finished")
        self.assertFalse(opened.exists())
        os.write(master, b"\r")
        wait_for(b'{"github-keys": "completed"}')

    def test_tailscale_ignores_lookalike_urls_and_reports_launch_failure(self):
        pane = deploy_mux.Pane([])
        with patch.object(deploy_mux.os, "read", return_value=(
            b"# Tailscale SSH requires an additional check.\n"
            b"# To authenticate, visit: https://login.tailscale.com.example.org/a/test\n"
            b"Other URL: https://login.tailscale.com/a/test\n"
        )), patch.object(deploy_mux.subprocess, "Popen", side_effect=FileNotFoundError) as opener:
            pane.drain()
            pane.open_auth_url()
            opener.assert_not_called()
            pane.auth_url = "https://login.tailscale.com/a/test"
            pane.open_auth_url()
            self.assertTrue(pane.browser_failed)

    def test_dashboard_can_open_a_github_link_when_gh_does_not_prompt(self):
        pane = deploy_mux.Pane([])
        url = "https://github.com/login/device"
        with patch.object(deploy_mux.os, "read", return_value=(
            f"Open this URL to continue in your web browser: {url}\r\n".encode()
        )), patch.object(deploy_mux.subprocess, "Popen", return_value=Mock(poll=lambda: 1)) as opener:
            pane.drain()
            self.assertEqual(pane.browser_auth, "github-auth")
            pane.open_auth_url()
            self.assertEqual(opener.call_args.args[0][1:], (url,))
            pane.poll_browser()
            self.assertTrue(pane.browser_failed)


if __name__ == "__main__":
    unittest.main()
