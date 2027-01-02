import contextvars
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_SOURCE = None
non_interactive = contextvars.ContextVar("i4_deploy_non_interactive", default=False)
STRICT_SSH = ("ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8")
PROBE_SSH = (*STRICT_SSH, "-o", "BatchMode=yes")
SSH_UNREACHABLE = re.compile(
    r"Could not resolve hostname|Connection (?:refused|timed out|reset|closed)|"
    r"Operation timed out|No route to host|Network is unreachable", re.I
)


class DeployError(Exception):
    pass


class TargetUnavailable(DeployError):
    pass


def ssh_unavailable(args, returncode, stderr=""):
    # OpenSSH uses 255 for transport/authentication errors. SFTP can report
    # connection problems with exit 1 instead, so also use captured diagnostics.
    tailscale_ssh = tuple(args[:2]) == ("tailscale", "ssh")
    if returncode == 255 and (args[0] in ("ssh", "sftp", "scp") or tailscale_ssh):
        return True
    return (args[0] in ("sftp", "scp") or tailscale_ssh) and bool(SSH_UNREACHABLE.search(stderr))


def target_unavailable(error):
    return isinstance(error, TargetUnavailable) or (
        isinstance(error, subprocess.CalledProcessError) and isinstance(error.cmd, (tuple, list))
        and ssh_unavailable(error.cmd, error.returncode)
    )


def batch_environment(env):
    if not non_interactive.get():
        return env
    return dict(os.environ if env is None else env, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="false", SSH_ASKPASS_REQUIRE="never",
                GH_PROMPT_DISABLED="1", TF_IN_AUTOMATION="1", I4_DEPLOY_NON_INTERACTIVE="1",
                TERM="dumb", NO_COLOR="1")


def run(*args, cwd=None, **kwargs):
    if non_interactive.get():
        kwargs["env"] = batch_environment(kwargs.get("env"))
        if kwargs.get("input") is None:
            kwargs.setdefault("stdin", subprocess.DEVNULL)
        if args[0] in ("ssh", "scp"):
            args = (args[0], "-o", "BatchMode=yes", *args[1:])
    return subprocess.run(args, cwd=ROOT if cwd is None else cwd, check=True, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def probe(*args, input=None, timeout=20, ok=(0,), detached=False, cwd=None, env=None, binary=False,
          detail_prefix=None):
    kwargs = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        result = subprocess.run(args, cwd=ROOT if cwd is None else cwd, env=batch_environment(env),
                                capture_output=True, text=not binary,
                                timeout=timeout, start_new_session=detached, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise DeployError(f"{args[0]} timed out after {timeout}s") from error
    if result.returncode not in ok:
        stderr = result.stderr.decode(errors="replace") if binary else result.stderr
        lines = stderr.strip().splitlines()
        message = next((line.strip() for line in lines if line.lstrip().lower().startswith("error:")),
                       lines[-1].strip() if lines else f"{args[0]} exited with code {result.returncode}")
        if ssh_unavailable(args, result.returncode, stderr):
            raise TargetUnavailable(next((line for line in lines if SSH_UNREACHABLE.search(line)), message))
        if detail_prefix:
            for i, line in enumerate(lines):
                if line.strip().startswith(detail_prefix):
                    # Preserve wrapped diagnostics, not the rest of the command output.
                    detail = "\n".join(lines[i:]).split("\n\n", 1)[0]
                    message += " — " + " ".join(detail.split())[:500]
                    break
        raise DeployError(message)
    return result


def confirm(message, *, default=False):
    if non_interactive.get() or not sys.stdin.isatty():
        return False
    try:
        reply = input(f"{message} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except EOFError:
        return False
    return reply in ("y", "yes") or (not reply and default)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


_shared_inputs = contextvars.ContextVar("i4_shared_inputs", default=(None, None))


@contextmanager
def shared_inputs(*, snapshot_dir=None):
    """Reuse read-only derivations in this phase; allow opt-in worker sharing."""
    shared = {}
    token = _shared_inputs.set((shared, snapshot_dir))
    try:
        yield shared
    finally:
        _shared_inputs.reset(token)


def cached(shared, key, compute):
    """Compute once per shared-inputs scope, or on every call if unshared."""
    if shared is None:
        shared, _ = _shared_inputs.get()
    if shared is None:
        return compute()
    if key not in shared:
        shared[key] = compute()
    return shared[key]


def worker_input_snapshot(name, compute):
    """Return a shared refresh input, or None outside a worker refresh."""
    _, directory = _shared_inputs.get()
    if directory is not None:
        return cached(None, ("snapshot", name),
                      lambda: shared_snapshot(directory / f"inputs.{name}.json", compute))
    return None


COMMAND_ERRORS = (DeployError, OSError, subprocess.CalledProcessError, ValueError, KeyError)


def shared_snapshot(path, compute):
    """Share a JSON result or command failure under a per-input lock."""
    with path.open("a+", encoding="utf-8") as snapshot:
        fcntl.flock(snapshot, fcntl.LOCK_EX)
        snapshot.seek(0)
        try:
            result = json.load(snapshot)
        except json.JSONDecodeError:
            # Empty on first use (or incomplete if the first worker was killed).
            try:
                result = {"value": compute()}
            except COMMAND_ERRORS as error:
                result = {"error": str(error), "unavailable": target_unavailable(error)}
            payload = json.dumps(result)
            snapshot.seek(0)
            snapshot.truncate()
            snapshot.write(payload)
        if "error" in result:
            error_type = TargetUnavailable if result["unavailable"] else DeployError
            raise error_type(result["error"])
        return result["value"]
