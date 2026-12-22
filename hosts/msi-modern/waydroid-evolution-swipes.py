#!/usr/bin/env python3
"""Translate gameplay keys to touches only in Evolution's Sway window."""

import json
import re
import signal
import subprocess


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
ACTIONS.update({key: ACTIONS[arrow] for key, arrow in MOVEMENT_ALIASES.items()})
# Relative targets measured in the battlefield view. The reload gauge follows
# the player, so its vertical position differs when standing and in cover.
TAPS = {"space": ((43, 70), (43, 80)), "r": ((94, 92),), "t": ((21, 67),)}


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


def send_touch(key):
    key = MOVEMENT_ALIASES.get(key, key)
    if not game_focused():
        return
    status = run("waydroid", "status")
    address = re.search(r"^IP address:\s*(\d+\.\d+\.\d+\.\d+)$", status, re.M)
    if not address or not re.search(r"^Container:\s*RUNNING$", status, re.M):
        return
    serial = address[1] + ":5555"
    if run("adb", "-s", serial, "get-state", check=False).strip() != "device":
        run("adb", "connect", serial)

    if key in TAPS:
        touch = "\n".join(
            f'input touchscreen tap "$((w * {x} / 100))" "$((h * {y} / 100))"'
            for x, y in TAPS[key]
        )
    else:
        start, end = (3, 1) if key in ("Left", "Up") else (1, 3)
        if key in ("Up", "Down"):
            touch = f'swipe "$((w / 2))" "$((h * {start} / 4))" "$((w / 2))" "$((h * {end} / 4))" 180'
        else:
            touch = f'swipe "$((w * {start} / 4))" "$((h / 2))" "$((w * {end} / 4))" "$((h / 2))" 180'
        touch = "input touchscreen " + touch
    # Waydroid may have changed Android windows since the Sway focus event.
    # Use the current Android resolution (including any wm size override).
    run(
        "adb", "-s", serial, "shell",
        f"""dumpsys window | grep 'mCurrentFocus=.* {re.escape(PACKAGE)}/' >/dev/null || exit 0
size=$(wm size | tail -n 1)
size=${{size##* }}
w=${{size%x*}}
h=${{size#*x}}
[ "$w" -gt 0 ] && [ "$h" -gt 0 ] || exit 1
{touch}""",
    )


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
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                # Transient Sway/ADB failures must not kill the daemon;
                # the next event retries.
                print(f"Event handling failed: {exc}", flush=True)
    finally:
        events.terminate()
        events.wait()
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
