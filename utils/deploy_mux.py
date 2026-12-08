"""A small POSIX process dashboard. Each interactive worker owns its tty."""

import codecs
from collections import deque
from contextlib import ExitStack, suppress
import curses
import errno
import fcntl
import os
import re
import selectors
import signal
import subprocess
import sys
import termios
import textwrap
import time


FINAL = {"completed", "failed", "blocked"}
PROMPT = re.compile(r"(?:password|passphrase)[^\n]*:\s*$|press (?:enter|return)|one-time code|"
                    r"enter (?:a value|PIN)|confirm user presence|touch your security key|"
                    r"\[[Yy]/[Nn]\]|\?\s*$", re.I | re.M)
ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def controlling_terminal():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class Pane:
    def __init__(self, command):
        self.command = command
        self.state = "queued"
        self.proc = self.fd = None
        self.lines = deque(maxlen=2000)
        self.tail = ""
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.attention = False
        self.echo = True

    def start(self, interactive, size):
        if interactive:
            master, slave = os.openpty()
            try:
                termios.tcsetwinsize(slave, size)
                self.proc = subprocess.Popen(self.command, stdin=slave, stdout=slave, stderr=slave,
                                             preexec_fn=controlling_terminal,
                                             env=dict(os.environ, TERM="dumb", NO_COLOR="1",
                                                      GPG_TTY=os.ttyname(slave)))
                self.fd = master
            except BaseException:
                os.close(master)
                raise
            finally:
                os.close(slave)
        else:
            self.proc = subprocess.Popen(self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, start_new_session=True)
            self.fd = self.proc.stdout.fileno()

    def drain(self):
        try:
            data = os.read(self.fd, 16384)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            data = b""
        chunk = self.decoder.decode(data, final=not data)
        rows = (self.tail + chunk).split("\n")
        self.lines.extend(row.rstrip("\r").rsplit("\r", 1)[-1][-4096:] for row in rows[:-1])
        self.tail = rows[-1][-4096:]
        if PROMPT.search("\n".join(rows)[-1024:]):
            self.attention = True
        return data

    def close(self):
        if self.fd is not None:
            if self.proc.stdout:
                self.proc.stdout.close()
            else:
                os.close(self.fd)
            self.fd = None


def draw(screen, names, panes, selected, events, finished, offset):
    height, width = screen.getmaxyx()
    sidebar = min(max(map(len, names)) + 13, width // 2)
    left = max(1, width - sidebar - 1)
    screen.erase()

    def put(y, x, s, limit, style=0):
        with suppress(curses.error):
            screen.addnstr(y, x, s, max(0, limit), style)

    first = max(0, selected - max(0, height - 3))
    for row, name in enumerate(names[first:first + max(1, height - 1)]):
        pane = panes.get(name)
        state = ("INPUT?" if pane.attention and pane.state == "running" else pane.state) if pane else ""
        put(row, left + 1, f"{name} {state}", sidebar,
            curses.A_REVERSE if first + row == selected else curses.A_NORMAL)
    pane = panes.get(names[selected])
    lines = [*pane.lines, pane.tail] if pane else events
    available = max(1, height - 2)
    wrapped = []
    for line in reversed(lines):
        clean = "".join(c for c in ESCAPE.sub("", line).expandtabs(4) if c.isprintable())
        wrapped.extend(reversed(textwrap.wrap(clean, left) or [""]))
        if len(wrapped) >= offset + available:
            break
    for row, line in enumerate(reversed(wrapped[offset:offset + available])):
        put(row, 0, line, left)
    help_text = "Finished — Enter to exit" if finished else "↑/↓ tab | PgUp/Dn log | type into selected job | Ctrl-C cancel"
    put(height - 1, 0, help_text, width - 1, curses.A_REVERSE)
    screen.refresh()
    return available, left


def dashboard(screen, commands, deps, history):
    panes = {name: Pane(command) for name, command in commands.items()}
    names = ["Overview", *panes]
    events = [f"{name}: {state} {detail}" for name, state, detail in history]
    for name in panes:
        events.append(f"{name}: waiting for {', '.join(deps[name])}" if deps[name] else f"{name}: queued")
    selected = offset = 0
    size = (24, 80)
    if screen:
        screen.timeout(40)
        screen.keypad(True)
        with suppress(curses.error):
            curses.curs_set(0)

    def transition(name, state):
        panes[name].state = state
        message = f"{time.strftime('%H:%M:%S')}  {name}: {state}"
        events.append(message)
        if not screen:
            print(message, flush=True)

    with selectors.DefaultSelector() as selector:
        try:
            while True:
                for name, pane in panes.items():
                    if pane.state == "queued":
                        parents = [panes[key].state for key in deps[name]]
                        if any(state in {"failed", "blocked"} for state in parents):
                            transition(name, "blocked")
                        elif all(state == "completed" for state in parents):
                            pane.start(bool(screen), size)
                            selector.register(pane.fd, selectors.EVENT_READ, name)
                            transition(name, "running")
                    if pane.state == "running" and pane.fd is None and pane.proc.poll() is not None:
                        transition(name, "completed" if pane.proc.returncode == 0 else "failed")
                    elif screen and pane.fd is not None:
                        # Catch prompts that disable echo but print nothing (or
                        # write to /dev/tty instead of the usual output streams).
                        with suppress(termios.error):
                            echo = bool(termios.tcgetattr(pane.fd)[3] & termios.ECHO)
                            if pane.echo and not echo and not pane.attention:
                                pane.attention = True
                                events.append(f"{name}: terminal echo off; may need input")
                            pane.echo = echo
                for key, _ in selector.select(0 if screen else 0.05):
                    name = key.data
                    pane = panes[name]
                    attention = pane.attention
                    data = pane.drain()
                    if pane.attention and not attention:
                        events.append(f"{name}: may need input; select its tab")
                    if not data:
                        selector.unregister(key.fd)
                        pane.close()
                    elif not screen:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                done = all(p.state in FINAL for p in panes.values())
                if not screen:
                    if done:
                        break
                    continue
                new_size = draw(screen, names, panes, selected, events, done, offset)
                if new_size != size:
                    size = new_size
                    for pane in panes.values():
                        if pane.fd is not None:
                            termios.tcsetwinsize(pane.fd, size)
                try:
                    key = screen.get_wch()
                except curses.error:
                    continue
                if key in (curses.KEY_UP, curses.KEY_LEFT, curses.KEY_DOWN, curses.KEY_RIGHT):
                    step = -1 if key in (curses.KEY_UP, curses.KEY_LEFT) else 1
                    selected = (selected + step) % len(names)
                    offset = 0
                elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                    offset = max(0, offset + size[0] * (1 if key == curses.KEY_PPAGE else -1))
                elif done and key in ("\n", "\r", "q", curses.KEY_ENTER):
                    break
                elif (pane := panes.get(names[selected])) and pane.fd is not None:
                    chars = {curses.KEY_BACKSPACE: "\x7f", curses.KEY_ENTER: "\r",
                             curses.KEY_DC: "\x1b[3~"}.get(key, key)
                    if isinstance(chars, str):
                        os.write(pane.fd, chars.encode())
                        if chars in ("\n", "\r"):
                            pane.attention = False
        finally:
            active = [p for p in panes.values() if p.proc and p.state not in FINAL]
            for pane in active:
                with suppress(ProcessLookupError):
                    os.killpg(pane.proc.pid, signal.SIGINT)
            for pane in active:
                try:
                    # In particular, give the isolated gh login time to revoke
                    # its token (logout has its own 45-second timeout).
                    pane.proc.wait(timeout=50 if pane is panes.get("github-keys") else 3)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(pane.proc.pid, signal.SIGKILL)
                    pane.proc.wait()
                pane.close()
    return {name: pane.state for name, pane in panes.items()}


def multiplex(commands, deps, history):
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    # Workers have independent sessions. Don't leave them deploying if the
    # outer terminal disappears or the coordinator is terminated normally.
    with ExitStack() as cleanup:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            cleanup.callback(signal.signal, sig, signal.signal(sig, interrupt))
        if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
            return curses.wrapper(dashboard, commands, deps, history)
        return dashboard(None, commands, deps, history)
