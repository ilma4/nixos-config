# Refresh an interactive Zsh after a Nix system switch

[The Zsh configuration](../home/zsh.nix) records the target of
`/run/current-system` at startup. [The Powerlevel10k segment](../dotfiles/p10k.zsh)
already calls `nix-shell-stale` when it renders, using Zsh's builtin `zstat`. The
manual `i4-latest-shell` function replaces the shell with a fresh login Zsh
in the same terminal. It keeps selected session variables, not the entire
interactive environment. Standalone Home Manager has the warning but not
the system-shell replacement.

## What the check costs

```sh
python3 tests/shell/benchmark-zsh-generation.py
```

Warm, unchanged symlink on **msi-modern** (NixOS x86-64, Zsh 5.9.2), nine
rounds in shuffled order. Median added wall time per call relative to an
empty check in the same round:

| Check | Added time |
|---|---:|
| Current builtin check | 5.8 µs (0.006 ms) |
| Drop `-L`; handle absent/non-symlink path with one quiet `zstat` | 8.6 µs |
| Two-second throttle, mostly skipped calls | 0.4 µs |
| External `$(readlink ...)` | 1,474 µs (1.47 ms) |

These are batched check timings, not full prompt, tail-latency, or shell
restart measurements. The one-`zstat` variant actually lost here: tracing
showed it still does a stat and a readlink, and the redirection adds work.
Both locked host configs (msi-modern and quicksilver) have the helper
and Zsh 5.9.2; the timings are from Linux only. To time the check on macOS,
run the same benchmark with the Nix Zsh
(`--zsh /run/current-system/sw/bin/zsh`).

## Automatic refresh

[The hook](../home/zsh-generation-refresh.zsh) is installed in interactive Zsh.
The hook checks once per prompt before Powerlevel10k renders. Asynchronous
redraws only read the cached flag. If the shell is stale, the terminal is
interactive, and no jobs are tracked, the hook runs `i4-latest-shell` by
default. Shells without the helper still only warn. If the helper returns
instead of replacing the shell, the hook keeps the warning and disables
automatic retries in that shell.

Run `python3 tests/shell/zsh-generation-refresh.py` to test the hook in a
pseudo-terminal with a temporary generation link and a stand-in for the
refresh helper. It checks warning-only mode, failure handling, deferral while
a job runs, and replacement with the same PID once the job exits.

The job guard is not a state-preservation guarantee. Aliases, functions,
exports and options set interactively, the previous command's status, and
in-memory history can be lost. When a restart is deferred, the warning and
manual fallback remain available. This checks system activation, not
independent Home Manager changes.

A shell already sitting at a prompt won't check until the next `precmd`.
One command can therefore still run with the old environment. A clock throttle
can delay detection further without a meaningful prompt improvement here.
On Linux, inotify could monitor the symlink's parent; on macOS a different
watcher would be needed. Either way a notification could only mark the shell
stale safely, not replace it while a command is running or input is being
edited. Prefer the builtin check; only add a watcher if idle notification
becomes a requirement.
