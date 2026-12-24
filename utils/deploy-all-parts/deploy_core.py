import contextvars
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_SOURCE = None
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


def run(*args, cwd=None, **kwargs):
    return subprocess.run(args, cwd=ROOT if cwd is None else cwd, check=True, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def probe(*args, input=None, timeout=20, ok=(0,), detached=False, cwd=None, env=None, binary=False):
    kwargs = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        result = subprocess.run(args, cwd=ROOT if cwd is None else cwd, env=env,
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
        raise DeployError(message)
    return result


def confirm(message, *, default=False):
    if not sys.stdin.isatty():
        return False
    try:
        reply = input(f"{message} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except EOFError:
        return False
    return reply in ("y", "yes") or (not reply and default)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


_shared_inputs = contextvars.ContextVar("i4_shared_inputs", default=None)


@contextmanager
def shared_inputs():
    """Share expensive, read-only input derivations within one status run.

    Deriving desired inputs (``nix eval`` of constants.nix, the BC250 bundle,
    ``infocmp``, file fingerprints) is the dominant cost of a status check,
    and a worker derives them twice: once to build the job and again to
    compare live state. Inside this context each derivation is computed
    once and reused; outside it every call recomputes, as before.
    """
    token = _shared_inputs.set({})
    try:
        yield _shared_inputs.get()
    finally:
        _shared_inputs.reset(token)


def cached(shared, key, compute):
    """Compute once per shared-inputs scope, or on every call if unshared."""
    if shared is None:
        shared = _shared_inputs.get()
    if shared is None:
        return compute()
    if key not in shared:
        shared[key] = compute()
    return shared[key]


COMMAND_ERRORS = (DeployError, OSError, subprocess.CalledProcessError, ValueError, KeyError)
