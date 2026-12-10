import json
import math
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backup_common import (
    json_text,
    read_json,
    require,
    run_command,
    run_restic,
    write_atomic,
)


def select_snapshots(snapshots, repo):
    require(isinstance(snapshots, list), "Expected a snapshot list")
    paths = sorted(repo["paths"])
    return [
        snapshot
        for snapshot in snapshots
        if snapshot.get("hostname") == repo["hostname"]
        and sorted(snapshot.get("paths", [])) == paths
    ]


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


def compare_snapshots(left, right):
    left_keys = {snapshot_key(snapshot) for snapshot in left}
    right_keys = {snapshot_key(snapshot) for snapshot in right}
    return len(left_keys - right_keys), len(right_keys - left_keys)


def load_state(file):
    try:
        state = read_json(file)
    except FileNotFoundError:
        return {"repos": {}}
    require(isinstance(state.get("repos"), dict), "Invalid collector state")
    return state


def relay_state(service):
    idle = {"running": 0, "started": 0, "success": 0}
    if not service:
        return {**idle, "success": 1}
    try:
        result = run_command(
            [
                "systemctl",
                "show",
                service,
                "-p",
                "ActiveState",
                "-p",
                "InactiveExitTimestampMonotonic",
            ],
            max_buffer=1024**2,
            timeout=10,
        )
    except OSError:
        return idle
    if result.returncode != 0:
        return idle

    properties = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    state = properties.get("ActiveState")
    uptime_text = Path("/proc/uptime").read_text(encoding="utf-8").split(" ", 1)[0]
    try:
        start = float(properties["InactiveExitTimestampMonotonic"].strip() or "0") / 1e6
        uptime = float(uptime_text.strip() or "0")
    except (KeyError, ValueError):
        return idle
    if not state or not math.isfinite(start) or not math.isfinite(uptime):
        return idle
    running = int(state in ("activating", "active", "deactivating"))
    return {
        "running": running,
        "started": math.floor(time.time() - uptime + start) if running else 0,
        "success": 1,
    }


def push_metrics(url, output):
    request = Request(
        url,
        data=output.encode("utf-8"),
        headers={"Content-Type": "text/plain; version=0.0.4"},
        method="PUT",
    )
    try:
        with urlopen(request, timeout=10) as response:
            require(
                200 <= response.status < 300, f"Pushgateway returned {response.status}"
            )
    except HTTPError as error:
        error.close()
        raise ValueError(f"Pushgateway returned {error.code}") from error


def collect(config):
    state = load_state(config["stateFile"])
    now = int(time.time())
    snapshots = {}
    observations = {}
    repositories = config["repositories"]
    timeout = config.get("commandTimeoutSeconds")
    if timeout is None:
        timeout = 300

    for repo in repositories:
        name = repo["name"]
        previous = state["repos"].get(name)
        if previous is None:
            previous = {"count": 0, "latest": 0, "lastSuccess": 0}
        observation = {**previous, "success": 0}
        try:
            result = run_restic(
                repo, "--no-lock", "snapshots", "--json", timeout=timeout
            )
            require(result.returncode == 0, f"restic snapshots failed: {result.stderr}")
            selected = select_snapshots(json.loads(result.stdout), repo)
            for snapshot in selected:
                snapshot_key(snapshot)
            latest = max(
                (snapshot_milliseconds(snapshot) for snapshot in selected), default=0
            )
            observation.update(
                count=len(selected),
                latest=max(latest, 0) / 1000,
                lastSuccess=int(time.time()),
                success=1,
            )
            snapshots[name] = selected
        except Exception as error:  # noqa: BLE001 - malformed snapshots must not stop other inspections.
            print(f"Failed to inspect {name}: {error}", file=sys.stderr)
        observations[name] = observation

    left_name, right_name = config["compare"]
    left_repo = next((repo for repo in repositories if repo["name"] == left_name), None)
    right_repo = next(
        (repo for repo in repositories if repo["name"] == right_name), None
    )
    require(
        left_repo and right_repo and left_repo["source"] == right_repo["source"],
        "Invalid comparison repositories",
    )
    previous = state.get("comparison")
    if previous is None:
        previous = {"missingLeft": 0, "missingRight": 0, "lastSuccess": 0}
    comparison = {**previous, "success": 0}
    if left_name in snapshots and right_name in snapshots:
        comparison["missingLeft"], comparison["missingRight"] = compare_snapshots(
            snapshots[left_name], snapshots[right_name]
        )
        comparison.update(lastSuccess=int(time.time()), success=1)

    lines = []

    def metric(name, help_text, samples):
        lines.extend([f"# HELP {name} {help_text}", f"# TYPE {name} gauge"])
        for labels, value in samples:
            require(
                type(value) in (float, int) and math.isfinite(value),
                f"Invalid value for {name}",
            )
            label_text = ",".join(
                f"{key}={json_text(label)}" for key, label in labels.items()
            )
            suffix = "{" + label_text + "}" if label_text else ""
            lines.append(f"{name}{suffix} {str(value).removesuffix('.0')}")

    def repository_samples(field):
        return [
            (
                {"source": repo["source"], "repo": repo["name"]},
                observations[repo["name"]][field],
            )
            for repo in repositories
        ]

    metric(
        "backup_snapshot_count",
        "Number of matching snapshots currently stored.",
        repository_samples("count"),
    )
    metric(
        "backup_latest_snapshot_timestamp_seconds",
        "Creation time of the newest matching snapshot, or zero for an empty repository.",
        repository_samples("latest"),
    )
    metric(
        "backup_collection_success",
        "Whether the latest repository inspection succeeded.",
        repository_samples("success"),
    )
    metric(
        "backup_collection_last_success_timestamp_seconds",
        "Time of the latest successful repository inspection.",
        repository_samples("lastSuccess"),
    )
    source = left_repo["source"]
    metric(
        "backup_missing_snapshots",
        "Snapshots present in repo but absent or different in destination.",
        [
            (
                {"source": source, "repo": left_name, "destination": right_name},
                comparison["missingLeft"],
            ),
            (
                {"source": source, "repo": right_name, "destination": left_name},
                comparison["missingRight"],
            ),
        ],
    )
    source_labels = {"source": source}
    metric(
        "backup_comparison_success",
        "Whether both repositories could be compared in this collection.",
        [(source_labels, comparison["success"])],
    )
    metric(
        "backup_comparison_last_success_timestamp_seconds",
        "Time of the latest successful comparison.",
        [(source_labels, comparison["lastSuccess"])],
    )
    relay = relay_state(config.get("relayService"))
    metric(
        "backup_relay_running",
        "Whether the relay is currently starting, copying or stopping.",
        [(source_labels, relay["running"])],
    )
    metric(
        "backup_relay_started_timestamp_seconds",
        "Start time of the active relay, or zero when inactive.",
        [(source_labels, relay["started"])],
    )
    metric(
        "backup_relay_state_success",
        "Whether the relay service state could be inspected.",
        [(source_labels, relay["success"])],
    )
    metric(
        "backup_monitor_last_run_timestamp_seconds",
        "Start time of the latest collector run.",
        [({}, now)],
    )

    output = "\n".join(lines) + "\n"
    write_atomic(
        config["stateFile"],
        json_text({"repos": observations, "comparison": comparison}),
        0o600,
    )
    push_metrics(config["pushgatewayUrl"], output)
    return output


if __name__ == "__main__":
    require(len(sys.argv) > 1 and sys.argv[1], "Expected collector config file")
    collect(read_json(sys.argv[1]))
