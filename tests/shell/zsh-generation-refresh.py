#!/usr/bin/env python3
"""Exercise the generation hook in an isolated Zsh with a pseudo-terminal."""

import errno
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import tempfile
import time


HOOK = Path(__file__).resolve().parents[2] / "home/zsh-generation-refresh.zsh"
RC = r"""
zmodload -F zsh/stat b:zstat
zstat -A initial +link "$ZDOTDIR/system" || exit 1
function nix-shell-stale {
  local -a gen
  zstat -A gen +link "$ZDOTDIR/system" && [[ $initial[1] != $gen[1] ]]
}
function i4-latest-shell {
  exec "$TEST_ENV" -i HOME="$HOME" ZDOTDIR="$ZDOTDIR" TERM=dumb \
    TEST_ENV="$TEST_ENV" TEST_ZSH="$TEST_ZSH" "$TEST_ZSH" -i
}
source "$ZDOTDIR/hook.zsh"
function render { print -r -- "stale:$_i4_shell_stale"; }
add-zsh-hook precmd render
PS1='refresh> '
print -r -- "boot:$initial[1]:$$:${TEST_LOCAL-unset}"
"""


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".zshrc").write_text(RC)
        (root / "hook.zsh").symlink_to(HOOK)
        (root / "system").symlink_to("gen1")
        zsh, env = shutil.which("zsh"), shutil.which("env")
        if not (zsh and env):
            raise RuntimeError("zsh and env are required")
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(zsh, [zsh, "-i"], {
                "HOME": tmp, "ZDOTDIR": tmp, "TERM": "dumb",
                "TEST_ENV": env, "TEST_ZSH": zsh,
            })

        def prompt(command=None):
            if command is not None:
                os.write(fd, command.encode() + b"\n")
            output = b""
            deadline = time.monotonic() + 5
            while not output.endswith(b"refresh> "):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                    raise TimeoutError(output)
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise EOFError(output)
                output += chunk
            return output

        try:
            output = prompt()
            assert f"boot:gen1:{pid}:unset".encode() in output and b"stale:0" in output, output
            output = prompt("TEST_LOCAL=keep; sleep 20 &")
            assert b"stale:0" in output and b"boot:" not in output, output

            (root / "next").symlink_to("gen2")
            (root / "next").replace(root / "system")
            output = prompt(":")
            assert b"stale:1" in output and b"boot:" not in output, output
            output = prompt("kill %1; wait")
            assert f"boot:gen2:{pid}:unset".encode() in output and b"stale:0" in output, output
            output = prompt(":")
            assert b"boot:" not in output and b"stale:0" in output, output

            prompt("unfunction i4-latest-shell")
            (root / "next").symlink_to("gen3")
            (root / "next").replace(root / "system")
            output = prompt(":")
            assert b"stale:1" in output and b"boot:" not in output, output
            output = prompt("function i4-latest-shell { print -r -- 'refresh failed'; return 1; }")
            assert b"\r\nrefresh failed\r\n" in output and b"stale:1" in output, output
            output = prompt(":")
            assert b"refresh failed" not in output and b"stale:1" in output, output

            os.write(fd, b"exit\n")
            try:
                while select.select([fd], [], [], 5)[0] and os.read(fd, 65536):
                    pass
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux PTY EOF
                    raise
        finally:
            os.close(fd)
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                os.kill(pid, signal.SIGHUP)
                os.waitpid(pid, 0)
    print("Zsh generation refresh: OK")


if __name__ == "__main__":
    main()
