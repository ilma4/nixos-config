"""A small POSIX process dashboard. Each interactive worker owns its tty."""

import codecs
from collections import deque
from contextlib import ExitStack, suppress
import curses
from dataclasses import dataclass
import errno
import fcntl
from itertools import chain
from math import ceil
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
FINISH_DELAY = 5
SPINNER_HZ = 8
STATE_STYLE = {
    # Label, marker, and ANSI foreground color. Color is never the only cue.
    "queued": ("Queued", ".", 37),
    "running": ("Running", ">", 36),
    "input": ("INPUT?", "?", 36),
    "auth": ("Tailscale login", "?", 36),
    "github-auth": ("GitHub login", "?", 36),
    "completed": ("Success", "+", 32),
    "deployed": ("Up to date", "+", 32),
    "reported": ("Reported", "+", 32),
    "pending": ("Pending", "~", 33),
    "failed": ("Failed", "x", 31),
    "unknown": ("Unknown", "?", 31),
    "unavailable": ("Unavailable", "[offline]", 208),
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
GITHUB_AUTH = re.compile(r"Press Enter to open (https://github\.com/login/\S+) in your browser", re.I)
GITHUB_LOGIN_URL = re.compile(
    r"\s*Open this URL to continue in your web browser:[ \t]*(https://github\.com/login/\S+)[ \t]*"
)
ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ENTER = ("\n", "\r", curses.KEY_ENTER)
MOUSE_CLICK = curses.BUTTON1_CLICKED | curses.BUTTON1_RELEASED


@dataclass(frozen=True)
class ClickTarget:
    y: int
    x: int
    height: int
    width: int
    tab: str | None = None  # No tab means activate the selected job's login.

    def contains(self, y, x):
        return self.y <= y < self.y + self.height and self.x <= x < self.x + self.width


def clicked_target(targets):
    with suppress(curses.error):
        _, x, y, _, buttons = curses.getmouse()
        if buttons & MOUSE_CLICK:
            return next((target for target in targets if target.contains(y, x)), None)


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
    def __init__(self, command, *, expects_input=True):
        self.command = command
        # Jobs that can never prompt (e.g. passwordless local deploys) must
        # not be flagged as needing input from prompt-like output or a
        # transient echo-off; see dashboard().
        self.expects_input = expects_input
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
            state = self.browser_auth or ("input" if self.attention and self.expects_input else state)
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

    def drain(self, log=None):
        try:
            data = os.read(self.fd, 16384)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            data = b""
        chunk = self.decoder.decode(data, final=not data)
        previous_tail = self.tail
        rows = (previous_tail + chunk).split("\n")
        if log is not None:
            self.tail = rows.pop()
            if not data or len(self.tail) >= 65536:
                # Do not lose the last unterminated line or buffer indefinitely.
                rows.append(self.tail)
                self.tail = ""
            for row in rows:
                if line := clean_line(row):
                    log(line)
            return data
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
                if self.expects_input and PROMPT.search(recent):
                    self.attention = True
        return data

    def clear_browser_prompt(self):
        self.browser_auth = self.auth_url = None
        self.browser_failed = False

    def poll_browser(self):
        if self.browser is not None and (status := self.browser.poll()) is not None:
            self.browser_failed = status != 0
            self.browser = None
            return True
        return False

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

    def activate_login(self):
        if self.fd is None:
            return
        if self.auth_url:
            self.open_auth_url()
        elif self.browser_auth == "github-auth":
            # gh is waiting for Enter before it opens its authentication URL.
            os.write(self.fd, b"\r")
            self.attention = False
            self.clear_browser_prompt()

    def close(self):
        if self.fd is not None:
            if self.proc.stdout:
                self.proc.stdout.close()
            else:
                os.close(self.fd)
            self.fd = None


def clean_line(line):
    if line.isprintable():
        return line
    line = line.rstrip("\r").rsplit("\r", 1)[-1]
    return "".join(c for c in ESCAPE.sub("", line).expandtabs(4) if c.isprintable())


def char_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def clip(line, width):
    if line.isascii():
        return line[:width]
    for i, char in enumerate(line):
        width -= char_width(char)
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


def target_groups(names, groups):
    """Keep first-seen group and member order; ungrouped targets stay standalone."""
    grouped = {}
    for name in names:
        group, label = groups.get(name, (None, name))
        grouped.setdefault((group, None if group else name), []).append((name, label))
    for (group, _), members in grouped.items():
        yield group, members


def draw_tiles(canvas, panes, deps, history, now, offset, y, x, height, width, styles, spinner, targets, groups):
    details = {name: (state, label, detail) for name, state, label, detail in overview_tiles(panes, deps, history, now)}
    tiles = []
    for group, members in target_groups(details, groups):
        # A small terminal can show up to height - 2 members per group frame.
        limit = height - 2
        tiles.extend((group, members[i:i + limit]) for i in range(0, len(members), limit))
    tile_height = max(4, max((len(members) + 2 for _, members in tiles), default=0))
    inner_width = width - 2
    columns = max(1, min(4, (inner_width + 1) // 23))
    capacity = (height // tile_height) * columns
    pages = max(1, (len(tiles) + capacity - 1) // capacity)
    page = min(offset // capacity, pages - 1)
    offset = page * capacity
    title = f"Overview  {page + 1}/{pages}" if pages > 1 else "Overview"
    canvas.frame(y - 1, x - 1, height + 2, width + 2, title, styles["running"])
    tile_width = (inner_width + 1) // columns - 1
    for index, (group, members) in enumerate(tiles[offset:offset + capacity]):
        row, col = divmod(index, columns)
        top, left = y + row * tile_height, x + 1 + col * (tile_width + 1)
        if group:
            canvas.frame(top, left, tile_height, tile_width, abbreviate(group, tile_width - 5), styles["running"])
            name_width = min(max(len(label) for _, label in members), tile_width // 2)
            for line, (name, member) in enumerate(members, start=1):
                state, label, detail = details[name]
                marker = spinner if state == "running" else STATE_STYLE[state][1]
                preview = clean_line(detail.split("\n", 1)[0])
                text = f"{marker} {abbreviate(member, name_width):{name_width}} {label}"
                if preview:
                    text += f" — {preview}"
                canvas.put(top + line, left + 1, abbreviate(text, tile_width - 2), tile_width - 2, styles[state])
                if name in panes:
                    targets.append(ClickTarget(top + line, left + 1, 1, tile_width - 2, name))
            continue
        name, _ = members[0]
        state, label, detail = details[name]
        if name in panes:
            targets.append(ClickTarget(top, left, tile_height, tile_width, name))
        marker = spinner if state == "running" else STATE_STYLE[state][1]
        canvas.frame(top, left, tile_height, tile_width, abbreviate(name, tile_width - 5), styles[state])
        canvas.put(top + 1, left + 2, f"{marker} {label}", tile_width - 3, styles[state])
        preview = abbreviate(clean_line(detail.split("\n", 1)[0]), tile_width - 3)
        canvas.put(top + 2, left + 2, preview, tile_width - 3)
    if not tiles:
        canvas.put(y, x + 1, "No jobs to run.", width - 1)
    return capacity, offset


def wrap_log_line(line, width, auth_url, gh_prompt):
    line = clean_line(line)
    if not auth_url and gh_prompt and (match := GITHUB_AUTH.search(line)):
        auth_url = match[1]
    start = line.find(auth_url) if auth_url else -1
    end = start + len(auth_url) if start >= 0 else -1
    cursor = 0
    for segment in textwrap.wrap(line, width) or [""]:
        if start < 0:
            yield segment, 0, 0
            continue
        # textwrap drops whitespace at the edges but preserves the text.
        index = line.find(segment, cursor)
        cursor = index + len(segment)
        yield segment, max(0, start - index), max(0, end - index)


def draw_log(canvas, pane, offset, y, x, height, width, targets, link_style):
    auth_url = pane.auth_url if pane.fd is not None else None
    gh_prompt = pane.fd is not None and pane.browser_auth == "github-auth"
    wrapped = []
    # Include the trailing partial line, which can be a live login prompt.
    for line in chain((pane.tail,) if pane.tail else (), reversed(pane.lines)):
        if len(wrapped) >= offset + height:
            break
        wrapped.extend(reversed(list(wrap_log_line(line, width, auth_url, gh_prompt))))
    offset = min(offset, max(0, len(wrapped) - height))
    for row, (line, start, end) in enumerate(reversed(wrapped[offset:offset + height])):
        canvas.put(y + row, x, line, width)
        link = clip(line, width)[start:end]
        if link:
            left = x + sum(map(char_width, line[:start]))
            cells = sum(map(char_width, link))
            canvas.put(y + row, left, link, cells, link_style | curses.A_UNDERLINE)
            targets.append(ClickTarget(y + row, left, 1, cells))
    return height, offset


def sidebar_width(names, width):
    # Reserve room for the offline badge and part of the job name even at MIN_WIDTH.
    return min(max(19, max(map(len, names)) + 15), max(19, width // 3))


def draw(screen, names, panes, deps, history, selected, exit_in, offset, styles, now, groups=None):
    groups = groups or {}
    height, width = screen.getmaxyx()
    screen.erase()
    canvas = Canvas(screen)
    targets = []
    finished_hint = f"Finished — continuing in {exit_in}s | Enter/q now" if exit_in is not None else ""
    if height < MIN_HEIGHT or width < MIN_WIDTH:
        hint = finished_hint or "Resize terminal | Ctrl-C cancel"
        canvas.put(0, 0, hint, width, curses.A_BOLD)
        screen.refresh()
        return None, 1, offset, targets

    sidebar = sidebar_width(names, width)
    panel_height, log_width = height - 4, width - sidebar - 3
    x = sidebar + 2
    spinner = "|/-\\"[int(now * SPINNER_HZ) % 4]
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
    tabs = [("Overview", "Overview", False)]
    for group, members in target_groups(names[1:], groups):
        if group:
            tabs.append((None, group, False))
        tabs.extend((name, label, bool(group)) for name, label in members)
    selected_row = next(i for i, (name, _, _) in enumerate(tabs) if name == names[selected])
    first = max(0, selected_row - panel_height + 1)
    for row, (name, label, grouped) in enumerate(tabs[first:first + panel_height], start=first):
        top = 2 + row - first
        if name is None:
            canvas.put(top, 2, abbreviate(label, sidebar - 3), sidebar - 3, curses.A_BOLD)
            continue
        pane = panes.get(name)
        state = pane.label(now)[0] if pane else "running"
        marker = (spinner if state == "running" else STATE_STYLE[state][1]) if pane else "#"
        prefix = f"{'>' if row == selected_row else ' '} {' ' if grouped else ''}{marker} "
        nav = prefix + abbreviate(label, sidebar - 2 - len(prefix))
        attr = styles[state] | (curses.A_REVERSE if row == selected_row else 0)
        canvas.put(top, 1, nav.ljust(sidebar - 2), sidebar - 2, attr)
        targets.append(ClickTarget(top, 1, 1, sidebar - 2, name))

    name = names[selected]
    if pane := panes.get(name):
        state, label = pane.label(now)
        marker = spinner if state == "running" else STATE_STYLE[state][1]
        group, member = groups.get(name, (None, name))
        title = f"{group} / {member}" if group else name
        canvas.frame(1, x - 1, height - 2, log_width + 2, f"{marker} {label} | {title}", styles[state])
        step, offset = draw_log(canvas, pane, offset, 2, x, panel_height, log_width, targets, styles["auth"])
    else:
        step, offset = draw_tiles(canvas, panes, deps, history, now, offset, 2, x,
                                  panel_height, log_width, styles, spinner, targets, groups)
    action = ""
    if finished_hint:
        help_text = finished_hint + " | ↑/↓ tabs | PgUp/Dn scroll"
    elif pane and pane.fd is not None and pane.browser_failed and pane.auth_url:
        action = "Click or Enter to retry"
        help_text = f"{action} | Browser didn't open; copy the URL"
    elif pane and pane.fd is not None and (pane.auth_url or pane.browser_auth == "github-auth"):
        action = "Click or Enter: open login"
        help_text = f"{action} | ↑/↓ or j/k tabs | Ctrl-C cancel"
    elif pane is None:
        help_text = "Click a tile or tab | ↑/↓ or j/k tabs | PgUp/Dn scroll | Ctrl-C cancel"
    else:
        help_text = "↑/↓ or j/k tabs | PgUp/Dn scroll | Type to reply | Ctrl-C cancel"
    canvas.put(height - 1, 0, help_text.ljust(width - 1), width - 1, curses.A_REVERSE)
    if action:
        targets.append(ClickTarget(height - 1, 0, 1, len(action)))
    screen.refresh()
    return (panel_height, log_width), step, offset, targets


def dashboard(screen, commands, deps, history, groups, *, plain=False):
    # `local:` jobs (host deploys and their audits) are passwordless:
    # `sudo -n update-to-latest.sh` and BatchMode probes never prompt, so
    # never show the input icon for them.
    panes = {name: Pane(command, expects_input=not name.startswith("local:"))
             for name, command in commands.items()}
    names = ["Overview", *(name for _, members in target_groups(panes, groups) for name, _ in members)]
    selected = offset = 0
    deadline = None
    redraw = True
    last_frame = None
    size = (24, 80)
    if screen:
        styles = dashboard_colors()
        screen.timeout(40)
        screen.keypad(True)
        with suppress(curses.error):
            curses.curs_set(0)
        with suppress(curses.error):
            curses.mousemask(MOUSE_CLICK)
        height, width = screen.getmaxyx()
        if height >= MIN_HEIGHT and width >= MIN_WIDTH:
            size = (height - 4, width - sidebar_width(names, width) - 3)

    def transition(name, state):
        nonlocal redraw
        pane = panes[name]
        pane.state = state
        redraw = True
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
                    if pane.poll_browser():
                        redraw = True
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
                            if pane.echo and not echo and pane.expects_input:
                                pane.attention = True
                            if pane.echo != echo:
                                redraw = True
                            pane.echo = echo
                for key, _ in selector.select(0 if screen else 0.05):
                    redraw = True
                    name = key.data
                    pane = panes[name]
                    log = (lambda line: print(f"[{name}] {line}", flush=True)) if plain else None
                    data = pane.drain(log)
                    if not data:
                        selector.unregister(key.fd)
                        pane.close()
                    elif not screen and not plain:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                done = all(p.state in FINAL for p in panes.values())
                if not screen:
                    if done:
                        break
                    continue
                now = time.monotonic()
                exit_in = None
                if done:
                    if deadline is None:
                        # The caller prints a summary. Only wait if the user
                        # is viewing a job log or may need one to diagnose a failure.
                        if not selected and not any(p.state in ("failed", "blocked") for p in panes.values()):
                            break
                        deadline = now + FINISH_DELAY
                    if now >= deadline:
                        break
                    exit_in = ceil(deadline - now)
                # Poll for input/output as often as before, but don't repaint
                # idle log text and tiles between spinner/countdown frames.
                frame = (exit_in, None if done else int(now * SPINNER_HZ))
                if redraw or frame != last_frame:
                    redraw, last_frame = False, frame
                    new_size, step, offset, targets = draw(screen, names, panes, deps, history, selected, exit_in,
                                                           offset, styles, now, groups)
                    if new_size and new_size != size:
                        size = new_size
                        for pane in panes.values():
                            if pane.fd is not None:
                                termios.tcsetwinsize(pane.fd, size)
                try:
                    key = screen.get_wch()
                except curses.error:
                    continue
                redraw = True
                pane = panes.get(names[selected])
                # Don't steal letters from passwords or other detected text prompts.
                typing = (pane and pane.fd is not None and pane.expects_input
                          and (not pane.echo or (pane.attention and not pane.browser_auth)))
                if key == curses.KEY_MOUSE:
                    if target := clicked_target(targets):
                        if target.tab is None and pane:
                            pane.activate_login()
                        elif target.tab is not None and target.tab != names[selected]:
                            selected = names.index(target.tab)
                            offset = 0
                elif key in (curses.KEY_UP, curses.KEY_LEFT, curses.KEY_DOWN, curses.KEY_RIGHT) or (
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
                    if key in ENTER and pane.browser_auth:
                        pane.activate_login()
                        continue
                    chars = {curses.KEY_BACKSPACE: "\x7f", curses.KEY_ENTER: "\r",
                             curses.KEY_DC: "\x1b[3~"}.get(key, key)
                    if isinstance(chars, str):
                        os.write(pane.fd, chars.encode())
                        if chars in ("\n", "\r"):
                            pane.attention = False
        finally:
            active = [(name, pane) for name, pane in panes.items() if pane.proc and pane.state not in FINAL]
            for _, pane in active:
                with suppress(ProcessLookupError):
                    os.killpg(pane.proc.pid, signal.SIGINT)
            for name, pane in active:
                try:
                    # In particular, give the isolated gh login time to revoke
                    # its token (logout has its own 45-second timeout).
                    pane.proc.wait(timeout=50 if name in ("github-keys", "github-keys-remove-extra") else 3)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(pane.proc.pid, signal.SIGKILL)
                    pane.proc.wait()
                pane.close()
    return {name: pane.state for name, pane in panes.items()}


def multiplex(commands, deps, history, *, groups=None, plain=False):
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    # Workers have independent sessions. Don't leave them deploying if the
    # outer terminal disappears or the coordinator is terminated normally.
    with ExitStack() as cleanup:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            cleanup.callback(signal.signal, sig, signal.signal(sig, interrupt))
        if not plain and sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
            return curses.wrapper(dashboard, commands, deps, history, groups or {})
        return dashboard(None, commands, deps, history, groups or {}, plain=plain)
