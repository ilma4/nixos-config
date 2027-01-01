import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from backup_common import (
    json_text,
    read_json,
    require,
    run_restic,
    snapshot_key,
    write_atomic,
)


def record_backup_status(metrics, exit_code):
    state_file = f"{metrics['file']}.json"
    try:
        partial = read_json(state_file).get("partial")
        require(
            type(partial) in (int, float) and partial in (0, 1),
            "Invalid partial backup state",
        )
        partial = int(partial)
    except FileNotFoundError:
        partial = 0
    if exit_code == 3:
        partial = 1
    elif exit_code == 0:
        partial = 0

    labels = "{source=" + json_text(metrics["source"]) + "}"
    now = int(time.time())
    output = "\n".join(
        [
            "# HELP backup_partial_unresolved A partial backup has occurred since the last complete backup.",
            "# TYPE backup_partial_unresolved gauge",
            f"backup_partial_unresolved{labels} {partial}",
            "# HELP backup_last_restic_exit_code Result of the latest restic backup command.",
            "# TYPE backup_last_restic_exit_code gauge",
            f"backup_last_restic_exit_code{labels} {exit_code}",
            "# HELP backup_last_attempt_timestamp_seconds Completion time of the latest restic backup attempt.",
            "# TYPE backup_last_attempt_timestamp_seconds gauge",
            f"backup_last_attempt_timestamp_seconds{labels} {now}",
            "",
        ]
    )
    write_atomic(state_file, json_text({"partial": partial}), 0o600, exact_mode=True)
    write_atomic(metrics["file"], output, 0o644, exact_mode=True)


def log_info(message):
    timestamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    print(
        "\n".join(
            f"{timestamp} {line}" for line in message.removesuffix("\n").split("\n")
        ),
        flush=True,
    )


def must_run_restic(repo, *args):
    result = run_restic(repo, *args)
    require(
        result.returncode == 0, f"restic failed for {repo['location']}: {result.stderr}"
    )
    return result.stdout


def repo_exists(repo):
    return run_restic(repo, "cat", "config").returncode == 0


def repo_exists_with_either_password(repo):
    return repo_exists(repo) or (
        repo["oldPasswordFile"] is not None
        and repo_exists({**repo, "passwordFile": repo["oldPasswordFile"]})
    )


def from_repo_args(repo):
    return [
        "--from-repo",
        repo["location"],
        "--from-password-file",
        repo["passwordFile"],
        *repo["extraArgs"],
    ]


def read_chunker(repo):
    chunker = json.loads(run_restic(repo, "--json", "cat", "config").stdout).get(
        "chunker_polynomial"
    )
    require(isinstance(chunker, str), "invalid repo chunker")
    return chunker


def init_repos(repos):
    source_repo = next((repo for repo in repos if repo_exists(repo)), None)
    missing_repos = [
        repo for repo in repos if not repo_exists_with_either_password(repo)
    ]
    if not missing_repos:
        return
    require(source_repo is not None, "No repo is accessible with the current password")
    for repo in missing_repos:
        must_run_restic(
            repo, "init", "--copy-chunker-params", *from_repo_args(source_repo)
        )


def rotate_key(repo):
    status = run_restic(repo, "cat", "config").returncode
    if status == 0:
        return
    require(status == 12, "Failed to check repository password")
    require(
        repo["oldPasswordFile"] is not None, f"No old password for {repo['location']}"
    )
    old_repo = {**repo, "passwordFile": repo["oldPasswordFile"]}
    must_run_restic(
        old_repo, "key", "passwd", "--new-password-file", repo["passwordFile"]
    )


def unlock_stale_locks(repo):
    # A killed restic process leaves a stale lock that blocks every later
    # exclusive operation (e.g. `forget --prune`) on that repository.
    # `restic unlock` without --remove-all only removes stale locks, so a
    # live backup holding a fresh lock is untouched. Best-effort: some
    # append-only remotes may refuse unlock, and the backup steps below
    # will surface any real error.
    result = run_restic(repo, "unlock")
    if result.returncode != 0:
        log_info(
            f"restic unlock failed for {repo['location']} (continuing): "
            f"{result.stderr.strip()}"
        )
    elif "successfully removed" in result.stdout:
        log_info(f"{repo['location']}: {result.stdout.strip()}")


def check_mount(repo):
    if mount := repo.get("requiredMount"):
        # Trigger the automount, but never initialize a repo on the bare rootfs.
        # stat(2) alone need not trigger an autofs mount.
        with os.scandir(mount):
            mounts = Path("/proc/self/mounts").read_text().splitlines()
        require(
            any(
                line.split()[1] == mount and line.split()[2] != "autofs"
                for line in mounts
            ),
            f"{mount} is not mounted",
        )


def init_staging(repos):
    local, *destinations = repos
    status = run_restic(local, "cat", "config").returncode
    if status != 10:  # Existing repo: the local key rotation step checks access.
        return
    # Only bootstrap a missing staging repo from an accessible existing copy.
    for repo in destinations:
        try:
            check_mount(repo)
            if repo_exists(repo):
                must_run_restic(
                    local, "init", "--copy-chunker-params", *from_repo_args(repo)
                )
                return
        except (OSError, ValueError) as error:
            log_info(str(error))
    raise ValueError("No accessible repository to initialize staging")


def list_snapshots(repo):
    snapshots = json.loads(must_run_restic(repo, "--no-lock", "snapshots", "--json"))
    require(isinstance(snapshots, list), "Expected a snapshot list")
    return snapshots


def copy_verified(local, destinations, keep_within, metrics):
    require(destinations, "Verified retention requires copy destinations")
    chunker = read_chunker(local)
    staged = {snapshot_key(s) for s in list_snapshots(local)}

    def copy(repo):
        check_mount(repo)
        if run_restic(repo, "cat", "config").returncode == 10:
            must_run_restic(
                repo, "init", "--copy-chunker-params", *from_repo_args(local)
            )
        rotate_key(repo)
        unlock_stale_locks(repo)
        require(read_chunker(repo) == chunker, "Repository chunkers differ")
        must_run_restic(repo, "copy", *from_repo_args(local))
        missing = staged - {snapshot_key(s) for s in list_snapshots(repo)}
        require(not missing, f"{len(missing)} staged snapshots missing after copy")
        log_info(f"Verified backup copy to {repo['location']}")
        if metrics:
            labels = f"source={json_text(metrics['source'])},destination={json_text(repo['name'])}"
            metric = "backup_copy_last_success_timestamp_seconds"
            write_atomic(
                f"{metrics['file']}.{repo['name']}.prom",
                f"# TYPE {metric} gauge\n{metric}{{{labels}}} {int(time.time())}\n",
                0o644,
                exact_mode=True,
            )

    failures = []
    with ThreadPoolExecutor(max_workers=len(destinations)) as pool:
        jobs = {pool.submit(copy, repo): repo for repo in destinations}
        for job in as_completed(jobs):
            if error := job.exception():
                failures.append(f"{jobs[job]['location']}: {error}")
                log_info(failures[-1])
    require(not failures, "Staging retained: " + "; ".join(failures))
    if keep_within is None:
        return

    # Never run a fresh policy deletion: a concurrent writer could have added
    # snapshots outside our verified set. Forget only verified full IDs.
    plan = json.loads(
        must_run_restic(
            local, "forget", "--dry-run", "--json", "--keep-within", keep_within
        )
    )
    expired = [
        s["id"]
        for group in plan
        for s in group.get("remove") or []
        if snapshot_key(s) in staged
    ]
    if expired:
        must_run_restic(local, "forget", "--prune", *expired)


def run_backup(config):
    local_repo, remote_repos = config["localRepo"], config["remoteRepos"]
    unlock_stale_locks(local_repo)
    if not config.get("independentCopies"):
        for repo in remote_repos:
            unlock_stale_locks(repo)
    if config["createSnapshots"]:
        excludes = [arg for path in config["excludes"] for arg in ("--exclude", path)]
        result = run_restic(local_repo, "backup", *excludes, *config["paths"])
        status = result.returncode
        if metrics := config.get("statusMetrics"):
            try:
                record_backup_status(metrics, status if status >= 0 else -1)
            except Exception as error:  # noqa: BLE001
                # Monitoring failure must not prevent copying an available snapshot.
                print(f"Failed to record backup status: {error}", file=sys.stderr)
        if status == 3:
            log_info(f"backup can't read some paths:\n{result.stderr}")
        else:
            require(status == 0, f"Backup failed: {result.stderr}")
            log_info("backup successfully made")

    if config.get("independentCopies"):
        copy_verified(
            local_repo, remote_repos, config["keepWithin"], config.get("statusMetrics")
        )
        return

    local_chunker = read_chunker(local_repo)
    require(
        all(read_chunker(repo) == local_chunker for repo in remote_repos),
        "Repository chunkers differ",
    )
    for repo in remote_repos:
        log_info(f"copying backup to {repo['location']}")
        must_run_restic(repo, "copy", *from_repo_args(local_repo))
        log_info(f"backup copied to {repo['location']}")
    if remote_repos:
        log_info("backup copied to all remote repos")

    if config["keepWithin"] is not None:
        must_run_restic(
            local_repo, "forget", "--prune", "--keep-within", config["keepWithin"]
        )
        log_info("backup successfully pruned")


def main(args):
    log_info(f"backup script started: {json_text(args)}")
    require(len(args) >= 2 and args[0] and args[1], "Expected command and config file")
    command, file = args[:2]
    if command == "init-staging":
        init_staging(read_json(file))
    elif command == "init-repos":
        init_repos(read_json(file))
    elif command == "rotate-keys":
        for repo in read_json(file):
            rotate_key(repo)
    elif command == "run-backup":
        run_backup(read_json(file))
    else:
        raise ValueError(f"Unknown command: {command}")


if __name__ == "__main__":
    main(sys.argv[1:])
