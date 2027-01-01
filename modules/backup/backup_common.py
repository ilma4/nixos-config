import json
import os
import re
import selectors
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_json(file):
    return json.loads(Path(file).read_text(encoding="utf-8"))


def write_atomic(file, contents, mode, *, exact_mode=False):
    temporary = f"{file}.{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(contents)
    if exact_mode:
        os.chmod(temporary, mode)
    os.replace(temporary, file)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run_command(args, *, max_buffer, timeout=None):
    """Capture both pipes, killing the command on timeout or excess output."""
    deadline = time.monotonic() + timeout if timeout else None

    def time_left():
        return None if deadline is None else max(0, deadline - time.monotonic())

    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        stdout, stderr = bytearray(), bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, stdout)
                selector.register(process.stderr, selectors.EVENT_READ, stderr)
                while selector.get_map():
                    remaining = time_left()
                    ready = selector.select(remaining) if remaining != 0 else []
                    if not ready:
                        raise subprocess.TimeoutExpired(args, timeout)
                    for key, _ in ready:
                        chunk = os.read(key.fd, 64 * 1024)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        key.data.extend(chunk)
                        if len(key.data) > max_buffer:
                            raise OSError(f"{args[0]} exceeded its output buffer")
            status = process.wait(timeout=time_left())
        except subprocess.TimeoutExpired:
            process.kill()
            raise TimeoutError(f"{args[0]} timed out after {timeout} seconds") from None
        except BaseException:
            process.kill()
            raise

    return subprocess.CompletedProcess(
        args,
        status,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def run_restic(repo, *args, timeout=None):
    return run_command(
        [
            "restic",
            "-r",
            repo["location"],
            "--password-file",
            repo["passwordFile"],
            *repo["extraArgs"],
            *args,
        ],
        max_buffer=100 * 1024**2,
        timeout=timeout,
    )


def snapshot_milliseconds(snapshot):
    timestamp = snapshot.get("time")
    try:
        date = datetime.fromisoformat(timestamp)
        if len(timestamp) == 10:
            date = date.replace(tzinfo=UTC)
        date = date.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Invalid snapshot time") from error
    # Restic includes sub-millisecond precision, but the collector uses milliseconds.
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return (date - epoch) // timedelta(milliseconds=1)


def snapshot_key(snapshot):
    snapshot_id = snapshot.get("id", "")
    require(
        isinstance(snapshot_id, str) and re.fullmatch(r"[a-f0-9]{64}", snapshot_id),
        "Invalid snapshot ID",
    )
    snapshot_milliseconds(snapshot)
    require(isinstance(snapshot.get("tree"), str), "Missing snapshot tree")
    original = snapshot.get("original")
    identity = original if original and original.strip("0") else snapshot_id
    # Copying changes id/parent. Original identity plus content metadata detects
    # missing historical snapshots and rewritten snapshots with the same original.
    return json_text(
        [
            identity,
            snapshot["time"],
            snapshot["tree"],
            snapshot.get("hostname"),
            snapshot.get("username"),
            snapshot.get("uid"),
            snapshot.get("gid"),
            sorted(snapshot.get("paths", [])),
            sorted(snapshot.get("excludes", [])),
            sorted(snapshot.get("tags", [])),
        ]
    )
