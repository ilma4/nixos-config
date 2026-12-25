import json
import sys
import time
from datetime import UTC, datetime

from backup_common import json_text, read_json, require, run_restic, write_atomic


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


def run_backup(config):
    local_repo, remote_repos = config["localRepo"], config["remoteRepos"]
    for repo in [local_repo, *remote_repos]:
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
    if command == "init-repos":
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
