#!/usr/bin/env python3
"""Translate gameplay keys to touches only in Evolution's Sway window."""

import json
import os
import re
import select
import signal
import subprocess
import time


PACKAGE = "com.my.evolution.android"
# Sway reports the Waydroid host client with this single app_id,
# regardless of which Android app is in front.
APP_ID = "Waydroid"
ACTIONS = {
    "Left": "waydroid-evolution-left",
    "Right": "waydroid-evolution-right",
    "Up": "waydroid-evolution-up",
    "Down": "waydroid-evolution-down",
    "space": "waydroid-evolution-reload",
    "r": "waydroid-evolution-gun",
    "t": "waydroid-evolution-teammate",
}
MOVEMENT_ALIASES = {"w": "Up", "a": "Left", "s": "Down", "d": "Right"}
# Duration of one swipe in milliseconds. The game recognises a swipe from
# its start/end positions, so the gesture does not need to be held across
# multiple frames: 1 ms keeps the touch sequence down/up ordered while
# removing almost all of the injected gesture delay.
SWIPE_DURATION_MS = 1
ACTIONS.update({key: ACTIONS[arrow] for key, arrow in MOVEMENT_ALIASES.items()})
# Relative targets measured in the battlefield view, as (x, y) fractions.
#  * space: reload-bar indicator when the game is in cover (crouched) and
#    when standing; the bar follows the unit's pose, so tap both spots.
#  * r: equipped weapon panel in the bottom-right corner, which starts a
#    reload when tapped.
#  * t: teammate target.
TAPS = {
    "space": ((0.4753, 0.6412), (0.4513, 0.5917)),
    "r": ((0.971, 0.958),),
    "t": ((0.21, 0.67),),
}


def log(msg):
    print(msg, flush=True)


def run(*args, check=True):
    return subprocess.run(
        args, check=check, stdout=subprocess.PIPE, text=True, timeout=5
    ).stdout


def sway(*args):
    return json.loads(run("swaymsg", "-r", *args))


def game_focused():
    pending = [sway("-t", "get_tree")]
    while pending:
        node = pending.pop()
        if node.get("focused"):
            return node.get("app_id") == APP_ID
        pending.extend(node.get("nodes", []))
        pending.extend(node.get("floating_nodes", []))
    return False


def set_bindings(enabled):
    if enabled:
        commands = [
            f'mode default bindsym --no-repeat {key} nop {action}'
            for key, action in ACTIONS.items()
        ]
    else:
        # unbindsym must be given the same flags as the bindsym, and
        # unbindsym is not a valid mode-subcommand, so do not prefix
        # it with "mode default".
        commands = [f'unbindsym --no-repeat {key}' for key in ACTIONS]
    sway("; ".join(commands))
    log(f"Waydroid Evolution keybindings {'enabled' if enabled else 'disabled'}")


# Cached ADB target, display size and a persistent `adb shell` session.
# Resolving the target takes ~200 ms (`waydroid status` alone) plus an
# `adb get-state`, and spawning `adb` plus a fresh Android shell costs
# ~15-20 ms per press, so they are resolved once and reused. The cache is
# dropped on ADB failure (with one retry), and the size is refreshed when
# the game gains Sway focus (see main()).
_state = {"serial": None, "size": None, "shell": None}


class AdbShell:
    """A persistent `adb shell sh` session.

    Commands are sent one at a time as a single line and terminated by a
    unique marker carrying the exit status. Output is discarded on the
    Android side, so reading a marker costs well under a millisecond.
    """

    _MARKER = "__waydroid_swipes_done__"
    _TIMEOUT = 5

    def __init__(self, serial):
        self._buffer = b""
        self._proc = subprocess.Popen(
            ["adb", "-s", serial, "shell", "sh"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )

    @property
    def alive(self):
        return self._proc is not None and self._proc.poll() is None

    def close(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        except OSError:
            pass
        if proc.stdout is not None:
            proc.stdout.close()

    def run(self, script):
        proc = self._proc
        if proc is None or proc.poll() is not None:
            raise subprocess.SubprocessError("adb shell is not running")
        # Join lines with `; ` so the whole command is a single shell line.
        # The subshell keeps an `exit 0` in the foreground guard from
        # terminating the persistent shell, and the marker reports whether
        # the Android side failed so the caller can reconnect and retry.
        script = "; ".join(
            line.strip() for line in script.splitlines() if line.strip()
        )
        command = f"( {script} ) >/dev/null 2>&1; echo {self._MARKER}$?\n"
        data = command.encode()
        try:
            while data:
                written = proc.stdin.write(data)
                data = data[written:]
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise subprocess.SubprocessError(
                f"adb shell write failed: {exc}"
            ) from exc

        marker = self._MARKER.encode()
        deadline = time.monotonic() + self._TIMEOUT
        while True:
            index = self._buffer.find(marker)
            if index != -1:
                end = self._buffer.find(b"\n", index)
                if end != -1:
                    status = self._buffer[index + len(marker):end]
                    self._buffer = self._buffer[end + 1:]
                    try:
                        code = int(status)
                    except ValueError as exc:
                        raise subprocess.SubprocessError(
                            f"adb shell sent malformed status: {status!r}"
                        ) from exc
                    if code != 0:
                        raise subprocess.SubprocessError(
                            f"Android command exited with status {code}"
                        )
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(["adb", "shell"], self._TIMEOUT)
            ready, _, _ = select.select([proc.stdout], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                raise subprocess.SubprocessError("adb shell closed")
            self._buffer += chunk


def _invalidate():
    shell = _state["shell"]
    _state["serial"] = None
    _state["size"] = None
    _state["shell"] = None
    if shell is not None:
        shell.close()


def _discover_serial():
    status = run("waydroid", "status")
    address = re.search(r"^IP address:\s*(\d+\.\d+\.\d+\.\d+)$", status, re.M)
    if not address or not re.search(r"^Container:\s*RUNNING$", status, re.M):
        return None
    serial = address[1] + ":5555"
    if run("adb", "-s", serial, "get-state", check=False).strip() == "device":
        return serial
    # `adb connect` exits 0 even when it fails (e.g. "failed to connect ...:
    # No route to host"), so verify the state rather than the exit code.
    run("adb", "connect", serial, check=False)
    if run("adb", "-s", serial, "get-state", check=False).strip() != "device":
        return None
    return serial


def _query_size(serial):
    # Take the last size reported by `wm size` (the Override size when one
    # is set, otherwise the Physical size), as before.
    output = run("adb", "-s", serial, "shell", "wm size", check=False)
    sizes = re.findall(r"(\d+)x(\d+)", output)
    if not sizes:
        return None
    w, h = sizes[-1]
    return (int(w), int(h)) if int(w) > 0 and int(h) > 0 else None


def _ensure_state():
    try:
        shell = _state["shell"]
        if shell is not None and not shell.alive:
            # The persistent session died (container restart, ADB
            # disconnect): rediscover everything on this press.
            shell.close()
            _state["shell"] = None
            _state["serial"] = None
            _state["size"] = None
        if _state["serial"] is None:
            serial = _discover_serial()
            if serial is None:
                return False
            _state["serial"] = serial
        if _state["size"] is None:
            size = _query_size(_state["serial"])
            if size is None:
                _invalidate()
                return False
            _state["size"] = size
        if _state["shell"] is None:
            shell = AdbShell(_state["serial"])
            _state["shell"] = shell
            shell.run("true")
    except (subprocess.SubprocessError, OSError):
        _invalidate()
        return False
    return True


def _touch_command(key, w, h):
    if key in TAPS:
        return "; ".join(
            f"cmd input touchscreen tap {int(w * x)} {int(h * y)}"
            for x, y in TAPS[key]
        )
    if key in ("Up", "Down"):
        # The game moves the shield independently of the swipe direction:
        # finger down (top -> bottom) goes into cover / raises the shield,
        # finger up (bottom -> top) stands up / lowers the shield.
        # Up must move the shield up (finger down), Down moves it down
        # (finger up).
        start, end = (1, 3) if key == "Up" else (3, 1)
        return (
            f"cmd input touchscreen swipe {w // 2} {h * start // 4} "
            f"{w // 2} {h * end // 4} {SWIPE_DURATION_MS}"
        )
    start, end = (3, 1) if key == "Left" else (1, 3)
    return (
        f"cmd input touchscreen swipe {w * start // 4} {h // 2} "
        f"{w * end // 4} {h // 2} {SWIPE_DURATION_MS}"
    )


def send_touch(key):
    key = MOVEMENT_ALIASES.get(key, key)
    # Bindings are only registered while the game is focused, so no Sway
    # focus re-check is needed here; the Android foreground check inside
    # the shell still guards against the Android window having changed
    # since the Sway focus event.
    for attempt in range(2):
        if not _ensure_state():
            return
        try:
            _state["shell"].run(
                f"""dumpsys window displays | grep 'mCurrentFocus=.* {re.escape(PACKAGE)}/' >/dev/null || exit 0
{_touch_command(key, *_state['size'])}"""
            )
            return
        except (subprocess.SubprocessError, OSError):
            # Cached serial/size/session may be stale (container restarted,
            # display resized): drop them and retry once with fresh values.
            _invalidate()
            if attempt == 1:
                raise


def main():
    enabled = False
    events = subprocess.Popen(
        ["stdbuf", "-oL", "swaymsg", "-m", "-r", "-t", "subscribe",
         '["window","workspace","binding","tick"]'],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        # The initial tick is delivered after the subscription is active.
        for line in events.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                binding = event.get("binding")
                if binding:
                    for key, action in ACTIONS.items():
                        if binding.get("command") == f"nop {action}":
                            try:
                                send_touch(key)
                            except (subprocess.SubprocessError, OSError) as exc:
                                print(f"Touch input failed: {exc}", flush=True)
                            break
                    continue
                focused = game_focused()
                if event.get("change") == "reload":
                    enabled = False  # Sway has discarded our runtime bindings.
                if focused != enabled:
                    set_bindings(focused)
                    enabled = focused
                    if focused:
                        # Establish/refresh the ADB connection when the
                        # game gains focus so the first key press takes
                        # the fast path. Failures are retried on the next
                        # key press.
                        _invalidate()
                        _ensure_state()
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                # Transient Sway/ADB failures must not kill the daemon;
                # the next event retries.
                print(f"Event handling failed: {exc}", flush=True)
    finally:
        events.terminate()
        events.wait()
        _invalidate()
        if enabled:
            try:
                set_bindings(False)
            except (subprocess.SubprocessError, OSError):
                pass  # Sway may have already exited.


if __name__ == "__main__":
    def stop(_signum, _frame):
        raise SystemExit

    signal.signal(signal.SIGTERM, stop)
    main()
