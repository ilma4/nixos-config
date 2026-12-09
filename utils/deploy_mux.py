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
import unicodedata


WORKER_PENDING = 10
WORKER_UNAVAILABLE = 11
FINAL = {"completed", "pending", "failed", "unavailable", "blocked"}
MIN_HEIGHT, MIN_WIDTH = 9, 42
STATE_STYLE = {
    # Label, marker, and ANSI foreground color. Color is never the only cue.
    "queued": ("Queued", ".", 37),
    "running": ("Running", ">", 36),
    "input": ("INPUT?", "?", 36),
    "auth": ("Tailscale login", "?", 36),
    "github-auth": ("GitHub login", "?", 36),
    "completed": ("Success", "+", 32),
    "deployed": ("Up to date", "+", 32),
    "pending": ("Pending", "~", 33),
    "failed": ("Failed", "x", 31),
    "unknown": ("Unknown", "?", 31),
    "unavailable": ("Unavailable", "!", 208),
    "blocked": ("Blocked", "-", 35),
    "skipped": ("Skipped", "-", 37),
    "unrecorded": ("Unrecorded", ".", 37),
    "interrupted": ("Interrupted", "x", 31),
}
PROMPT = re.compile(r"(?:password|passphrase)[^\n]*:\s*$|press (?:enter|return)|one-time code|"
                    r"enter (?:a value|PIN)|confirm user presence|touch your security key|"
                    r"\[[Yy]/[Nn]\]|\?\s*$", re.I | re.M)
TAILSCALE_AUTH = re.compile(r"Tailscale SSH requires an additional check|"
                            r"To authenticate, visit:\s*https://login\.tailscale\.com/", re.I)
TAILSCALE_LOGIN_URL = re.compile(
    r"\s*#?\s*To authenticate, visit:[ \t]*(https://login\.tailscale\.com/\S+)[ \t]*"
)
GITHUB_AUTH = re.compile(r"Press Enter to open https://github\.com/login/\S+ in your browser", re.I)
GITHUB_LOGIN_URL = re.compile(
    r"\s*Open this URL to continue in your web browser:[ \t]*(https://github\.com/login/\S+)[ \t]*"
)
ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ENTER = ("\n", "\r", curses.KEY_ENTER)


def worker_state(returncode):
    return {0: "completed", WORKER_PENDING: "pending",
            WORKER_UNAVAILABLE: "unavailable"}.get(returncode, "failed")


def color_state(state, label):
    term = os.environ.get("TERM", "dumb")
    if not sys.stdout.isatty() or term == "dumb" or os.environ.get("NO_COLOR"):
        return label
    color = STATE_STYLE[state][2]
    if color == 208:
        color = "38;5;208" if "256color" in term or os.environ.get("COLORTERM") else 33
    return f"\x1b[{color}m{label}\x1b[0m"


def dashboard_colors():
    colors = {}
    if not os.environ.get("NO_COLOR") and curses.has_colors():
        background = curses.COLOR_BLACK
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            pass
        for pair, color in enumerate(sorted({style[2] for style in STATE_STYLE.values()}), 1):
            foreground = (208 if curses.COLORS >= 256 else curses.COLOR_YELLOW) if color == 208 else color - 30
            with suppress(curses.error):
                curses.init_pair(pair, foreground, background)
                colors[color] = curses.color_pair(pair)
    return {state: colors.get(color, 0) | (curses.A_DIM if color == 37 else curses.A_BOLD)
            for state, (_, _, color) in STATE_STYLE.items()}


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
        self.browser_auth = self.auth_url = self.browser = None
        self.browser_failed = False
        self.echo = True
        self.started = self.ended = None

    def label(self, now):
        state = self.state
        if state == "running":
            state = self.browser_auth or ("input" if self.attention else state)
        label = STATE_STYLE[state][0]
        if self.started is not None:
            minutes, seconds = divmod(int((self.ended or now) - self.started), 60)
            label += f"  {minutes}:{seconds:02}"
        return state, label

    def preview(self):
        # Bound work per redraw, especially for jobs with quiet/blank output.
        for line in (self.tail, *(self.lines[-i] for i in range(1, min(5, len(self.lines)) + 1))):
            if text := clean_line(line).strip():
                return text
        return ""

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
        previous_tail = self.tail
        rows = (previous_tail + chunk).split("\n")
        self.lines.extend(row.rstrip("\r").rsplit("\r", 1)[-1][-4096:] for row in rows[:-1])
        self.tail = rows[-1][-4096:]
        recent = ESCAPE.sub("", "\n".join(rows)[-1024:])
        if TAILSCALE_AUTH.search(recent):
            self.browser_auth = "auth"
            for row in rows[:-1]:
                # Only open a complete, explicitly advertised HTTPS login URL
                # on the Tailscale login origin, never an arbitrary log link.
                if match := TAILSCALE_LOGIN_URL.fullmatch(clean_line(row)):
                    self.auth_url = match[1]
        elif GITHUB_AUTH.search(recent):
            # gh opens the browser itself once Enter reaches its PTY.
            if not GITHUB_AUTH.search(ESCAPE.sub("", previous_tail)):
                self.browser_auth = "github-auth"
                self.auth_url = None
        else:
            for row in rows[:-1]:
                # gh can print just the URL (e.g. with GH_PROMPT_DISABLED).
                if match := GITHUB_LOGIN_URL.fullmatch(clean_line(row)):
                    self.browser_auth, self.auth_url = "github-auth", match[1]
                    break
            else:
                if any(row.strip() for row in rows[:-1]):
                    self.clear_browser_prompt()
                if PROMPT.search(recent):
                    self.attention = True
        return data

    def clear_browser_prompt(self):
        self.browser_auth = self.auth_url = None
        self.browser_failed = False

    def poll_browser(self):
        if self.browser is not None and (status := self.browser.poll()) is not None:
            self.browser_failed = status != 0
            self.browser = None

    def open_auth_url(self):
        if self.browser is not None or not self.auth_url:
            return
        try:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            self.browser = subprocess.Popen((opener, self.auth_url), stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True)
            self.browser_failed = False
        except OSError:
            self.browser_failed = True

    def close(self):
        if self.fd is not None:
            if self.proc.stdout:
                self.proc.stdout.close()
            else:
                os.close(self.fd)
            self.fd = None


def clean_line(line):
    line = line.rstrip("\r").rsplit("\r", 1)[-1]
    return "".join(c for c in ESCAPE.sub("", line).expandtabs(4) if c.isprintable())


def clip(line, width):
    if line.isascii():
        return line[:width]
    for i, char in enumerate(line):
        if not unicodedata.combining(char):
            width -= 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if width < 0:
            return line[:i]
    return line


def abbreviate(line, width):
    head = clip(line, width)
    return head if head == line else clip(head, width - 1) + "…"


class Canvas:
    def __init__(self, screen):
        self.screen = screen

    def put(self, y, x, line, width, style=0):
        if width > 0:
            with suppress(curses.error):
                self.screen.addstr(y, x, clip(line, width), style)

    def frame(self, y, x, height, width, title, style):
        screen = self.screen
        screen.hline(y, x + 1, curses.ACS_HLINE, width - 2, style)
        screen.hline(y + height - 1, x + 1, curses.ACS_HLINE, width - 2, style)
        screen.vline(y + 1, x, curses.ACS_VLINE, height - 2, style)
        screen.vline(y + 1, x + width - 1, curses.ACS_VLINE, height - 2, style)
        screen.addch(y, x, curses.ACS_ULCORNER, style)
        screen.addch(y, x + width - 1, curses.ACS_URCORNER, style)
        screen.addch(y + height - 1, x, curses.ACS_LLCORNER, style)
        screen.addch(y + height - 1, x + width - 1, curses.ACS_LRCORNER, style)
        self.put(y, x + 2, f" {title} ", width - 3, style)


def overview_tiles(panes, deps, history, now):
    for name, pane in panes.items():
        state, label = pane.label(now)
        if state == "input":
            detail = "Select job to respond"
        elif state in ("auth", "github-auth"):
            detail = "Select tab, Enter" if pane.auth_url or state == "github-auth" else "Waiting for URL…"
        elif state in ("queued", "blocked") and deps[name]:
            waiting = ", ".join(parent for parent in deps[name] if panes[parent].state != "completed")
            detail = ("Needs " if state == "blocked" else "Waiting for ") + waiting
        else:
            detail = pane.preview() or ("Working…" if state == "running" else "")
        yield name, state, label, detail
    for name, state, detail in history:
        yield name, state, STATE_STYLE[state][0], detail


def draw_tiles(canvas, panes, deps, history, now, offset, y, x, height, width, styles, spinner):
    tiles = list(overview_tiles(panes, deps, history, now))
    inner_width = width - 2
    columns = max(1, min(4, (inner_width + 1) // 23))
    capacity = (height // 4) * columns
    pages = max(1, (len(tiles) + capacity - 1) // capacity)
    page = min(offset // capacity, pages - 1)
    offset = page * capacity
    title = f"Overview  {page + 1}/{pages}" if pages > 1 else "Overview"
    canvas.frame(y - 1, x - 1, height + 2, width + 2, title, styles["running"])
    tile_width = (inner_width + 1) // columns - 1
    for index, (name, state, label, detail) in enumerate(tiles[offset:offset + capacity]):
        row, col = divmod(index, columns)
        top, left = y + row * 4, x + 1 + col * (tile_width + 1)
        marker = spinner if state == "running" else STATE_STYLE[state][1]
        canvas.frame(top, left, 4, tile_width, abbreviate(name, tile_width - 5), styles[state])
        canvas.put(top + 1, left + 2, f"{marker} {label}", tile_width - 3, styles[state])
        preview = abbreviate(clean_line(detail.split("\n", 1)[0]), tile_width - 3)
        canvas.put(top + 2, left + 2, preview, tile_width - 3)
    if not tiles:
        canvas.put(y, x + 1, "No jobs to run.", width - 1)
    return capacity, offset


def draw_log(canvas, pane, offset, y, x, height, width):
    # The trailing partial line can be a prompt.
    wrapped = list(reversed(textwrap.wrap(clean_line(pane.tail), width)))
    for line in reversed(pane.lines):
        if len(wrapped) >= offset + height:
            break
        wrapped.extend(reversed(textwrap.wrap(clean_line(line), width) or [""]))
    offset = min(offset, max(0, len(wrapped) - height))
    for row, line in enumerate(reversed(wrapped[offset:offset + height])):
        canvas.put(y + row, x, line, width)
    return height, offset


def sidebar_width(names, width):
    return min(max(17, max(map(len, names)) + 6), width // 3)


def draw(screen, names, panes, deps, history, selected, finished, offset, styles, now):
    height, width = screen.getmaxyx()
    screen.erase()
    canvas = Canvas(screen)
    if height < MIN_HEIGHT or width < MIN_WIDTH:
        hint = "Finished — Enter to exit" if finished else "Resize terminal | Ctrl-C cancel"
        canvas.put(0, 0, hint, width, curses.A_BOLD)
        screen.refresh()
        return None, 1, offset

    sidebar = sidebar_width(names, width)
    panel_height, log_width = height - 4, width - sidebar - 3
    x = sidebar + 2
    spinner = "|/-\\"[int(now * 8) % 4]
    settled = sum(pane.state in FINAL for pane in panes.values())
    title = " DEPLOY MONITOR "
    count = f" {settled}/{len(panes)} finished "
    bar_width = min(28, width - len(title) - len(count) - 2)
    filled = bar_width * settled // len(panes) if panes else bar_width
    canvas.put(0, 0, title, len(title), styles["running"] | curses.A_REVERSE)
    canvas.put(0, len(title), "[", 1)
    canvas.put(0, len(title) + 1, "━" * filled, bar_width, styles["completed"])
    remainder = "┄" * (bar_width - filled) + "]" + count
    canvas.put(0, len(title) + 1 + filled, remainder, width - len(title) - 1 - filled)

    canvas.frame(1, 0, height - 2, sidebar, "Jobs", styles["running"])
    first = max(0, selected - panel_height + 1)
    for row, name in enumerate(names[first:first + panel_height], start=first):
        pane = panes.get(name)
        state = pane.label(now)[0] if pane else "running"
        marker = (spinner if state == "running" else STATE_STYLE[state][1]) if pane else "#"
        nav = f"{'>' if row == selected else ' '} {marker} {abbreviate(name, sidebar - 6)}"
        attr = styles[state] | (curses.A_REVERSE if row == selected else 0)
        canvas.put(2 + row - first, 1, nav.ljust(sidebar - 2), sidebar - 2, attr)

    name = names[selected]
    if pane := panes.get(name):
        state, label = pane.label(now)
        marker = spinner if state == "running" else STATE_STYLE[state][1]
        canvas.frame(1, x - 1, height - 2, log_width + 2, f"{marker} {label} | {name}", styles[state])
        step, offset = draw_log(canvas, pane, offset, 2, x, panel_height, log_width)
    else:
        step, offset = draw_tiles(canvas, panes, deps, history, now, offset, 2, x,
                                  panel_height, log_width, styles, spinner)
    if finished:
        help_text = "Finished — Enter/q exit | ↑/↓ or j/k tabs | PgUp/Dn scroll"
    elif pane and pane.fd is not None and pane.browser_failed and pane.auth_url:
        help_text = "Couldn't open browser — copy the URL or press Enter to retry"
    elif pane and pane.fd is not None and (pane.auth_url or pane.browser_auth == "github-auth"):
        help_text = "Enter: open login in browser | ↑/↓ or j/k tabs | Ctrl-C cancel"
    else:
        help_text = "↑/↓ or j/k tabs | PgUp/Dn scroll | Type to reply | Ctrl-C cancel"
    canvas.put(height - 1, 0, help_text.ljust(width - 1), width - 1, curses.A_REVERSE)
    screen.refresh()
    return (panel_height, log_width), step, offset


def dashboard(screen, commands, deps, history):
    panes = {name: Pane(command) for name, command in commands.items()}
    names = ["Overview", *panes]
    selected = offset = 0
    size = (24, 80)
    if screen:
        styles = dashboard_colors()
        screen.timeout(40)
        screen.keypad(True)
        with suppress(curses.error):
            curses.curs_set(0)
        height, width = screen.getmaxyx()
        if height >= MIN_HEIGHT and width >= MIN_WIDTH:
            size = (height - 4, width - sidebar_width(names, width) - 3)

    def transition(name, state):
        pane = panes[name]
        pane.state = state
        if state == "running":
            pane.started = time.monotonic()
        else:
            pane.ended = time.monotonic()
        if not screen:
            print(f"{time.strftime('%H:%M:%S')}  {name}: {state}", flush=True)

    with selectors.DefaultSelector() as selector:
        try:
            while True:
                for name, pane in panes.items():
                    pane.poll_browser()
                    if pane.state == "queued":
                        parents = [panes[key].state for key in deps[name]]
                        if any(state in FINAL and state != "completed" for state in parents):
                            transition(name, "blocked")
                        elif all(state == "completed" for state in parents):
                            pane.start(bool(screen), size)
                            selector.register(pane.fd, selectors.EVENT_READ, name)
                            transition(name, "running")
                    if pane.state == "running" and pane.fd is None and pane.proc.poll() is not None:
                        transition(name, worker_state(pane.proc.returncode))
                    elif screen and pane.fd is not None:
                        # Catch prompts that disable echo but print nothing (or
                        # write to /dev/tty instead of the usual output streams).
                        with suppress(termios.error):
                            echo = bool(termios.tcgetattr(pane.fd)[3] & termios.ECHO)
                            if pane.echo and not echo:
                                pane.attention = True
                            pane.echo = echo
                for key, _ in selector.select(0 if screen else 0.05):
                    name = key.data
                    pane = panes[name]
                    data = pane.drain()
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
                new_size, step, offset = draw(screen, names, panes, deps, history, selected, done,
                                              offset, styles, time.monotonic())
                if new_size and new_size != size:
                    size = new_size
                    for pane in panes.values():
                        if pane.fd is not None:
                            termios.tcsetwinsize(pane.fd, size)
                if done:
                    screen.timeout(-1)
                try:
                    key = screen.get_wch()
                except curses.error:
                    continue
                pane = panes.get(names[selected])
                # Don't steal letters from passwords or other detected text prompts.
                typing = pane and pane.fd is not None and (not pane.echo or (pane.attention and not pane.browser_auth))
                if key in (curses.KEY_UP, curses.KEY_LEFT, curses.KEY_DOWN, curses.KEY_RIGHT) or (
                    key in ("j", "k") and not typing
                ):
                    direction = -1 if key in (curses.KEY_UP, curses.KEY_LEFT, "k") else 1
                    selected = (selected + direction) % len(names)
                    offset = 0
                elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                    direction = 1 if key == curses.KEY_PPAGE else -1
                    offset = max(0, offset + step * direction * (1 if selected else -1))
                elif done and (key in ENTER or key == "q"):
                    break
                elif pane and pane.fd is not None:
                    if key in ENTER and (pane.auth_url or pane.browser_auth == "auth"):
                        pane.open_auth_url()
                        continue
                    chars = {curses.KEY_BACKSPACE: "\x7f", curses.KEY_ENTER: "\r",
                             curses.KEY_DC: "\x1b[3~"}.get(key, key)
                    if isinstance(chars, str):
                        os.write(pane.fd, chars.encode())
                        if chars in ("\n", "\r"):
                            pane.attention = False
                            if pane.browser_auth == "github-auth":
                                pane.clear_browser_prompt()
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
