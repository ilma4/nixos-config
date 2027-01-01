import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

BACKUP_DIR = Path(__file__).resolve().parents[2] / "modules" / "backup"
sys.path.insert(0, str(BACKUP_DIR))

from backup import (
    init_staging,
    list_snapshots,
    must_run_restic,
    record_backup_status,
    run_backup,
)
from backup_common import run_command
from monitor import (
    collect,
    compare_snapshots,
    relay_state,
    select_snapshots,
    snapshot_milliseconds,
)


@contextmanager
def gateway():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            received.append((self.headers["Content-Type"], body))
            self.send_response(self.server.status)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.status = 200
        url = f"http://127.0.0.1:{server.server_port}/metrics"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield url, received, server
        finally:
            server.shutdown()
            thread.join()


class BackupMonitoringTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="i4-backup-monitoring-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_script(self, script, *args):
        result = subprocess.run(
            [sys.executable, BACKUP_DIR / script, *args],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_partial_status_survives_failures_and_restarts(self):
        file = self.directory / "backup.prom"
        metrics = {"file": str(file), "source": "quicksilver"}
        previous_umask = os.umask(0o077)
        try:
            record_backup_status(metrics, 3)
            self.assertIn(
                'backup_partial_unresolved{source="quicksilver"} 1', file.read_text()
            )
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o644)
            self.assertEqual(
                stat.S_IMODE(file.with_suffix(".prom.json").stat().st_mode), 0o600
            )
            restarted = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"from backup import record_backup_status; record_backup_status({metrics!r}, 1)",
                ],
                check=False,
                cwd=BACKUP_DIR,
                capture_output=True,
                text=True,
            )
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            self.assertIn(
                'backup_partial_unresolved{source="quicksilver"} 1', file.read_text()
            )
            record_backup_status(metrics, 0)
            self.assertIn(
                'backup_partial_unresolved{source="quicksilver"} 0', file.read_text()
            )
        finally:
            os.umask(previous_umask)

    def test_compare_copied_ids_and_rewritten_snapshots(self):
        snapshot = {
            "id": "a" * 64,
            "time": "2026-10-01T04:00:00.123999999Z",
            "tree": "tree",
            "hostname": "mac",
            "username": "user",
            "uid": 1000,
            "gid": 1000,
            "paths": ["/home/user"],
            "tags": [],
        }
        copied = {**snapshot, "id": "b" * 64, "original": snapshot["id"]}
        self.assertEqual(compare_snapshots([snapshot], [copied]), (0, 0))
        self.assertEqual(
            compare_snapshots([snapshot], [{**copied, "original": "c" * 64}]), (1, 1)
        )
        self.assertEqual(
            compare_snapshots([snapshot], [{**copied, "tree": "changed"}]), (1, 1)
        )
        self.assertEqual(compare_snapshots([snapshot], []), (1, 0))
        self.assertEqual(
            compare_snapshots([snapshot], [{**snapshot, "original": "0" * 64}]), (0, 0)
        )
        self.assertEqual(
            select_snapshots(
                [snapshot, {**snapshot, "hostname": "other"}],
                {"hostname": "mac", "paths": ["/home/user"]},
            ),
            [snapshot],
        )
        self.assertEqual(snapshot_milliseconds(snapshot) % 1000, 123)
        self.assertEqual(
            snapshot_milliseconds(snapshot),
            snapshot_milliseconds(
                {**snapshot, "time": "2026-10-01T07:00:00.123+03:00"}
            ),
        )

    def test_command_output_limit(self):
        for descriptor in (1, 2):
            with (
                self.subTest(descriptor=descriptor),
                self.assertRaisesRegex(OSError, "exceeded its output buffer"),
            ):
                run_command(
                    [
                        sys.executable,
                        "-c",
                        f"import os; os.write({descriptor}, b'x' * 4096)",
                    ],
                    max_buffer=512,
                )

    def test_relay_state(self):
        result = subprocess.CompletedProcess(
            "systemctl",
            0,
            "ActiveState=activating\nInactiveExitTimestampMonotonic=5000000\n",
        )
        with (
            patch("monitor.run_command", return_value=result) as command,
            patch("monitor.Path.read_text", return_value="10.50 0.00\n"),
            patch("monitor.time.time", return_value=2000),
        ):
            self.assertEqual(
                relay_state(None), {"running": 0, "started": 0, "success": 1}
            )
            command.assert_not_called()
            self.assertEqual(
                relay_state("relay.service"),
                {"running": 1, "started": 1994, "success": 1},
            )
            result.stdout = "ActiveState=inactive\nInactiveExitTimestampMonotonic=0\n"
            self.assertEqual(
                relay_state("relay.service"), {"running": 0, "started": 0, "success": 1}
            )
            result.returncode = 1
            self.assertEqual(
                relay_state("relay.service"), {"running": 0, "started": 0, "success": 0}
            )

    def test_independent_copies_and_verified_retention(self):
        password = self.directory / "password"
        password.write_text("test-only")
        data = self.directory / "data"
        data.write_text("test")
        local, hdd, cloud = [
            {
                "location": str(self.directory / name),
                "passwordFile": str(password),
                "oldPasswordFile": None,
                "extraArgs": [],
            }
            for name in ("local", "hdd", "cloud")
        ]
        hdd["name"], cloud["name"] = "hdd", "hetzner"
        metrics = self.directory / "backup.prom"
        config = {
            "localRepo": local,
            "remoteRepos": [hdd, cloud],
            "independentCopies": True,
            "statusMetrics": {"file": str(metrics), "source": "nas-server"},
            "keepWithin": "7d",
            "paths": [str(data)],
            "excludes": [],
            "createSnapshots": True,
        }
        must_run_restic(local, "init")
        must_run_restic(local, "backup", "--time", "2020-01-01 04:00:00", str(data))
        hdd["requiredMount"] = str(self.directory)
        init_staging([local, hdd, cloud])
        with self.assertRaisesRegex(ValueError, "not mounted"):
            run_backup(config)
        self.assertFalse(Path(hdd["location"]).exists())
        self.assertFalse(Path(f"{metrics}.hdd.prom").exists())
        self.assertIn(
            'destination="hetzner"', Path(f"{metrics}.hetzner.prom").read_text()
        )
        self.assertEqual(len(list_snapshots(cloud)), 2)
        self.assertEqual(len(list_snapshots(local)), 2)

        del hdd["requiredMount"]
        with (
            patch.dict(cloud, passwordFile=str(self.directory / "missing")),
            self.assertRaisesRegex(ValueError, "Staging retained"),
        ):
            run_backup(config)
        self.assertEqual(len(list_snapshots(hdd)), 3)
        self.assertIn('destination="hdd"', Path(f"{metrics}.hdd.prom").read_text())
        self.assertEqual(len(list_snapshots(local)), 3)

        # A successful copy exit status alone is not sufficient.
        config["createSnapshots"] = False
        with (
            patch(
                "backup.list_snapshots",
                side_effect=lambda r: [] if r is cloud else list_snapshots(r),
            ),
            self.assertRaisesRegex(ValueError, "missing after copy"),
        ):
            run_backup(config)
        self.assertEqual(len(list_snapshots(local)), 3)
        run_backup(config)
        self.assertEqual(len(list_snapshots(local)), 2)
        for remote in (hdd, cloud):
            self.assertEqual(len(list_snapshots(remote)), 3)

    def test_collector_and_backup_with_real_repositories(self):
        password_file = self.directory / "password"
        password_file.write_text("temporary-test-password")
        data = self.directory / "data"
        data.write_text("backup monitoring integration test")
        left, right = self.directory / "left", self.directory / "right"

        def restic(repo, *args):
            result = subprocess.run(
                ["restic", "-r", repo, "--password-file", password_file, *args],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        def runner_repo(location):
            return {
                "location": str(location),
                "passwordFile": str(password_file),
                "oldPasswordFile": None,
                "extraArgs": [],
            }

        def repo(name, location):
            return {
                **runner_repo(location),
                "name": name,
                "source": "quicksilver",
                "hostname": "mac",
                "paths": [str(data)],
            }

        restic(left, "init")
        repos_file = self.directory / "repos.json"
        repos_file.write_text(json.dumps([runner_repo(left), runner_repo(right)]))
        self.run_script("backup.py", "init-repos", repos_file)
        restic(left, "backup", "--host", "mac", data)

        state_file = self.directory / "collector.json"
        config_file = self.directory / "config.json"
        with gateway() as (url, received, server):
            config = {
                "repositories": [repo("nas-hdd", left), repo("hetzner", right)],
                "compare": ["nas-hdd", "hetzner"],
                "stateFile": str(state_file),
                "pushgatewayUrl": url,
                "commandTimeoutSeconds": 5,
            }
            config_file.write_text(json.dumps(config))
            self.run_script("monitor.py", config_file)
            self.assertEqual(received[-1][0], "text/plain; version=0.0.4")
            self.assertIn(
                'backup_snapshot_count{source="quicksilver",repo="hetzner"} 0',
                received[-1][1],
            )
            self.assertIn(
                'backup_missing_snapshots{source="quicksilver",repo="nas-hdd",destination="hetzner"} 1',
                received[-1][1],
            )

            restic(
                right,
                "copy",
                "--from-repo",
                left,
                "--from-password-file",
                password_file,
            )
            output = collect(config)
            self.assertEqual(output, received[-1][1])
            self.assertIn(
                'backup_missing_snapshots{source="quicksilver",repo="nas-hdd",destination="hetzner"} 0',
                output,
            )
            # Only compare staging towards durable storage; old durable history
            # must not be reported as missing from a pruned staging repo.
            staging = self.directory / "staging"
            restic(staging, "init")
            config["repositories"].append(repo("staging", staging))
            config["directedComparisons"] = [["staging", "hetzner"]]
            output = collect(config)
            gap = 'backup_missing_snapshots{source="quicksilver",repo="staging",destination="hetzner"}'
            self.assertIn(f"{gap} 0", output)
            self.assertNotIn('destination="staging"', output)
            self.assertIn('backup_filesystem_free_ratio{repo="staging"}', output)
            restic(staging, "backup", "--host", "mac", data)
            self.assertIn(f"{gap} 1", collect(config))
            last_good = json.loads(state_file.read_text())

            config["repositories"][1]["location"] = str(
                self.directory / "does-not-exist"
            )
            with redirect_stderr(StringIO()) as errors:
                output = collect(config)
            self.assertIn("Failed to inspect hetzner:", errors.getvalue())
            self.assertNotIn(gap, output)
            failed = json.loads(state_file.read_text())
            self.assertEqual(
                failed["repos"]["hetzner"],
                {**last_good["repos"]["hetzner"], "success": 0},
            )
            self.assertEqual(
                failed["comparison"], {**last_good["comparison"], "success": 0}
            )
            self.assertIn(
                'backup_collection_success{source="quicksilver",repo="hetzner"} 0',
                output,
            )
            self.assertIn('backup_comparison_success{source="quicksilver"} 0', output)

            # Hung clients must also publish failures and preserve the last observation.
            fake_bin = self.directory / "fake-bin"
            fake_bin.mkdir()
            fake_restic = fake_bin / "restic"
            fake_restic.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5)\n")
            fake_restic.chmod(0o755)
            with (
                patch.dict(
                    os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}"
                ),
                redirect_stderr(StringIO()) as errors,
            ):
                output = collect({**config, "commandTimeoutSeconds": 0.05})
                self.assertEqual(errors.getvalue().count("restic timed out"), 3)
                self.assertIn(
                    'backup_collection_success{source="quicksilver",repo="nas-hdd"} 0',
                    output,
                )
                self.assertEqual(
                    json.loads(state_file.read_text())["repos"]["nas-hdd"]["count"], 1
                )

                # Save the observations even if publishing fails.
                server.status = 503
                state_file.unlink()
                with self.assertRaisesRegex(ValueError, "Pushgateway returned 503"):
                    collect({**config, "commandTimeoutSeconds": 0.05})
                self.assertEqual(
                    json.loads(state_file.read_text())["repos"]["nas-hdd"]["success"], 0
                )

        # A real partial snapshot still reaches the remote, while status reports code 3.
        if os.geteuid() == 0:
            self.skipTest("restic can read mode-000 files when run as root")
        metrics_file = self.directory / "integration.prom"
        unreadable = self.directory / "unreadable"
        unreadable.write_text("cannot be read by restic")
        unreadable.chmod(0o000)
        config_file.write_text(
            json.dumps(
                {
                    "localRepo": runner_repo(left),
                    "remoteRepos": [runner_repo(right)],
                    "createSnapshots": True,
                    "paths": [str(data), str(unreadable)],
                    "excludes": [],
                    "keepWithin": None,
                    "statusMetrics": {"file": str(metrics_file), "source": "test"},
                }
            )
        )
        self.run_script("backup.py", "run-backup", config_file)
        self.assertIn(
            'backup_partial_unresolved{source="test"} 1', metrics_file.read_text()
        )
        self.assertIn(
            'backup_last_restic_exit_code{source="test"} 3', metrics_file.read_text()
        )
        self.assertEqual(len(json.loads(restic(right, "snapshots", "--json"))), 2)
