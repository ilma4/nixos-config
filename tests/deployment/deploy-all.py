#!/usr/bin/env python3

import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import lzma
import os
from pathlib import Path
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utils" / "lib" / "deploy-all"))
from deploy_mux import worker_state


spec = importlib.util.spec_from_file_location(
    "deploy_all", Path(__file__).resolve().parents[2] / "utils" / "deploy-all.py"
)
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)

import deploy_audit as inventory
import deploy_bc250 as bc250
import deploy_cache as storage
import deploy_config as cfg
import deploy_core as core
import deploy_github as github
import deploy_hosts as hosts
import deploy_jobs as targets
import deploy_kindle as kindle
import deploy_keys as ssh_keys
import deploy_recovery as recovery
import deploy_repo as repo
import deploy_tailscale as tailscale

REVISION = "a" * 40


def device_key(byte):
    kind = b"ssh-ed25519"
    blob = len(kind).to_bytes(4, "big") + kind + (32).to_bytes(4, "big") + byte * 32
    return f"{kind.decode()} {base64.b64encode(blob).decode()}"


class TerraformWrapperTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = root / "infra" / "tailscale"
        directory.mkdir(parents=True)
        self.wrapper = directory / "terraform.sh"
        shutil.copyfile(Path(__file__).resolve().parents[2] / "infra/tailscale/terraform.sh", self.wrapper)
        (root / "secrets").mkdir()
        (root / "secrets/example.yaml").write_text("tailscale-terraform:\n")
        key = root / "fake-key"
        key.touch()
        original = root / "original checkout"
        original.mkdir()
        self.state = original / "terraform.tfstate"
        self.log = root / "calls.jsonl"
        self.env = dict(PATH=f"{root}{os.pathsep}{os.environ['PATH']}", HOME=str(root),
                        I4_TAILSCALE_STATE_FILE=str(self.state), SOPS_AGE_KEY_FILE=str(key),
                        CALLS=str(self.log))
        sops = root / "sops"
        sops.write_text("#!/usr/bin/env bash\nset -euo pipefail\necho dummy-credential\n")
        sops.chmod(0o700)
        terraform = root / "terraform"
        terraform.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path

cmd, *args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as log:
    print(json.dumps([cmd, *args]), file=log)
assert not any(arg.startswith("-state=") for arg in args)
backend = Path(os.getenv("TF_DATA_DIR", ".terraform")) / "backend"
if cmd == "init":
    backend.parent.mkdir(exist_ok=True)
    backend.write_text(next(arg.removeprefix("-backend-config=path=") for arg in args
                            if arg.startswith("-backend-config=path=")))
    sys.exit(0)
if cmd == "show":
    if args[-1].endswith("nas.plan"):
        print(json.dumps({"prior_state": {"values": {"root_module": {"resources": [
            {"address": "data.tailscale_device.nas", "values": {"node_id": "nas-node-id"}}
        ]}}}}))
    else:
        print(json.dumps({"values": {"root_module": {"resources": [
            {"address": "tailscale_dns_split_nameservers.home[0]",
             "values": {"nameservers": [] if os.getenv("NO_SPLIT_DNS") else ["192.168.1.200"]}}
        ]}}}))
    sys.exit(0)
state = Path(backend.read_text()).resolve()
real_state = Path(os.getenv("I4_TAILSCALE_STATE_FILE", "terraform.tfstate")).resolve()
if cmd == "plan":
    if "-target=data.tailscale_device.nas" in args:
        assert state != real_state
    else:
        assert state == real_state and state.stat().st_size
        sys.exit(2 if "-detailed-exitcode" in args else 0)
elif cmd == "apply":
    assert state == real_state and state.stat().st_size
elif cmd == "import":
    assert state != real_state
    if args[-2] == os.getenv("FAIL_IMPORT"):
        sys.exit("Error: mock import failure")
    if args[-2] == "tailscale_dns_split_nameservers.home[0]" and os.getenv("RACE"):
        real_state.write_text("concurrent state")
    with state.open("a") as f:
        print(args[-2], file=f)
elif cmd == "state" and args[0] == "rm":
    assert state != real_state
    state.write_text(state.read_text().replace(args[-1] + "\\n", ""))
else:
    sys.exit(f"Unexpected Terraform command: {cmd}")
""")
        terraform.chmod(0o700)

    def run_wrapper(self, action, *args, **env):
        return subprocess.run(("bash", str(self.wrapper), action, *args), capture_output=True,
                              text=True, env=dict(self.env, **env))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_status_imports_all_resources_once_and_preserves_detailed_exitcode(self):
        expected = [
            ["tailscale_acl.policy", "acl"],
            ["tailscale_tailnet_settings.settings", "tailnet_settings"],
            ["tailscale_dns_preferences.dns", "dns_preferences"],
            ["tailscale_dns_search_paths.search", "dns_search_paths"],
            ["tailscale_device_subnet_routes.nas", "nas-node-id"],
            ["tailscale_dns_split_nameservers.home[0]", "ilma4.home.arpa"],
        ]
        result = self.run_wrapper("status")
        self.assertEqual(result.returncode, 2, result.stderr)
        commands = self.calls()
        self.assertEqual([cmd[-2:] for cmd in commands if cmd[0] == "import"], expected)
        self.assertEqual(self.state.read_text().splitlines(), [address for address, _ in expected])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertFalse(any(cmd[0] == "apply" for cmd in commands))
        self.assertEqual(self.run_wrapper("status").returncode, 2)
        self.assertEqual([cmd[0] for cmd in self.calls()[len(commands):]], ["init", "plan"])

    def test_local_backend_keeps_default_path_spelling(self):
        state = self.wrapper.parent / "terraform.tfstate"
        state.write_text("existing state")
        del self.env["I4_TAILSCALE_STATE_FILE"]
        for overrides in ({}, {"I4_TAILSCALE_STATE_FILE": str(state)}):
            result = self.run_wrapper("status", **overrides)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("-backend-config=path=terraform.tfstate", self.calls()[-2])

    def test_missing_split_dns_does_not_leave_placeholder_in_saved_state(self):
        plan = str(self.state.with_suffix(".plan"))
        result = self.run_wrapper("save-plan", plan, NO_SPLIT_DNS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("tailscale_dns_split_nameservers", self.state.read_text())
        self.assertIn(f"-out={plan}", self.calls()[-1])
        result = self.run_wrapper("apply-plan", plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[-1], ["apply", "-input=false", plan])

    def test_failed_import_leaves_no_state_or_full_plan(self):
        result = self.run_wrapper("status", FAIL_IMPORT="tailscale_dns_search_paths.search")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mock import failure", result.stderr)
        self.assertEqual(list(self.state.parent.iterdir()), [])
        self.assertEqual(self.calls()[-1][0], "import")
        self.assertEqual(self.run_wrapper("status").returncode, 2)

    def test_concurrent_state_is_not_overwritten(self):
        result = self.run_wrapper("status", RACE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No state was replaced", result.stderr)
        self.assertEqual(self.state.read_text(), "concurrent state")

    def test_saved_plan_requires_existing_state(self):
        result = self.run_wrapper("apply-plan", str(self.state.with_suffix(".plan")))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("generate a new plan", result.stderr)
        self.assertEqual(self.calls(), [])


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.cache_file = self.home / "status.json"
        # A missing mock must never allow a deployment test to reach a real host.
        (self.home / "ssh").symlink_to(shutil.which("false"))
        self.enterContext(patch.dict(os.environ, PATH=f"{self.home}{os.pathsep}{os.environ['PATH']}"))
        # Run worker entry points in this interpreter so deployment commands
        # remain mocked. The dashboard integration tests use real subprocesses.
        def inline_workers(commands, deps, history, *, groups, plain):
            states = {}
            while len(states) != len(commands):
                for name, cmd in commands.items():
                    if name in states or not all(p in states for p in deps[name]):
                        continue
                    if any(states[p] != "completed" for p in deps[name]):
                        states[name] = "blocked"
                        continue
                    rc = deploy.worker(Path(cmd[-2]), name)
                    states[name] = worker_state(rc)
            return states

        self.enterContext(patch.object(deploy, "multiplex", side_effect=inline_workers))
        self.enterContext(patch.object(hosts, "nas_uses_laptop", return_value=False))
        self.enterContext(patch.object(inventory, "audit_targets", return_value=()))

    @unittest.skipUnless(shutil.which("jj"), "requires Jujutsu")
    def test_revision_workspace_uses_committed_files_and_leaves_dirty_checkout_alone(self):
        def verify_flake(flake, revision, content):
            self.assertTrue(flake.startswith("git+file://"))
            self.assertTrue(flake.endswith("?ref=HEAD"))
            if shutil.which("nix"):
                self.assertEqual(core.output(
                    "nix", "--extra-experimental-features", "nix-command flakes", "eval",
                    "--offline", "--no-update-lock-file", "--raw", f"{flake}#selected",
                ), f"{revision}:{content}")

        for mode in ("colocate", "no-colocate"):
            source = self.home / f"source checkout {mode}"
            source.mkdir()
            config = source / "config"
            (source / "flake.nix").write_text(
                '{ outputs = { self }: { selected = self.rev + ":" + builtins.readFile ./config; }; }'
            )
            with self.subTest(mode=mode), patch.object(core, "ROOT", source):
                core.run("jj", "git", "init", f"--{mode}", stdout=subprocess.DEVNULL)
                config.write_text("selected revision\n")
                core.run("jj", "commit", "-m", "workspace test", stdout=subprocess.DEVNULL)
                expected = repo.revision_at("@-")
                config.write_text("newer revision\n")
                core.run("jj", "commit", "-m", "newer revision", stdout=subprocess.DEVNULL)
                current = repo.revision_at("@-")
                repository = Path(repo.jj("git", "root")).resolve()
                config.write_text("uncommitted edit\n")
                with repo.flake_ref(current) as flake:
                    verify_flake(flake, current, "newer revision")
                with self.assertRaisesRegex(core.DeployError, "test failure"):
                    with repo.revision_workspace("@--"):
                        workspace = core.ROOT
                        self.assertNotEqual(workspace, source)
                        self.assertTrue((workspace / ".jj").exists())
                        self.assertTrue((workspace / ".git").is_file())
                        self.assertEqual(repo.clean_revision(), expected)
                        self.assertEqual((workspace / "config").read_text(), "selected revision\n")
                        self.assertEqual(tailscale.terraform_environment()["I4_TAILSCALE_STATE_FILE"],
                                         str(source / "infra" / "tailscale" / "terraform.tfstate"))
                        with repo.flake_ref(expected) as flake:
                            self.assertEqual(flake, f"git+{workspace.as_uri()}?ref=HEAD")
                            verify_flake(flake, expected, "selected revision")
                        raise core.DeployError("test failure")
                self.assertEqual(core.ROOT, source)
                self.assertFalse(workspace.exists())
                self.assertNotIn(workspace.parent.name, repo.jj("workspace", "list"))
                self.assertFalse(list((repository / "worktrees").glob("*")))
                self.assertEqual(repo.working_copy(), (current, True))
                self.assertEqual(config.read_text(), "uncommitted edit\n")

    @unittest.skipUnless(shutil.which("jj"), "requires Jujutsu")
    def test_revision_check_snapshots_once_when_clean_and_reports_untracked_paths(self):
        source = self.home / "repo"
        source.mkdir()
        with patch.object(core, "ROOT", source):
            core.run("jj", "git", "init", "--colocate", stdout=subprocess.DEVNULL)
            expected = repo.revision_at("@-")
            with patch.object(repo, "jj", wraps=repo.jj) as jj:
                self.assertEqual(repo.clean_revision(), expected)
            self.assertEqual(jj.call_count, 1)

            (source / "extra.nix").touch()
            self.assertEqual(repo.working_copy(), (expected, True))
            with self.assertRaisesRegex(core.DeployError, "A extra.nix"):
                repo.clean_revision()

    def test_revision_check_rejects_multiple_parents(self):
        with patch.object(repo, "jj", return_value=f"true\n{REVISION}\n{'b' * 40}"):
            with self.assertRaisesRegex(core.DeployError, "Expected exactly one commit at @-"):
                repo.clean_revision()

    def test_parent_flag_forwards_parent_revision_and_status_options(self):
        with (
            patch.object(sys, "argv", ["deploy-all.py", "--parent", "status", "--refresh"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(repo, "revision_workspace", return_value=nullcontext()) as workspace,
            patch.object(deploy, "show_status", return_value=0) as status,
        ):
            self.assertEqual(deploy.main(), 0)
        workspace.assert_called_once_with("@-")
        status.assert_called_once_with(self.cache_file, {}, refresh=True)

    def test_refresh_flag_also_accepts_explicit_and_implicit_deploy(self):
        for args, selection in ((["deploy", "--refresh"], "deploy"), (["--refresh"], None)):
            with (
                self.subTest(args=args),
                patch.object(sys, "argv", ["deploy-all.py", *args]),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(sys.stdout, "isatty", return_value=True),
                patch.object(storage, "cache_file", return_value=self.cache_file),
                patch.object(deploy, "deploy", return_value=0) as rollout,
            ):
                self.assertEqual(deploy.main(), 0)
                rollout.assert_called_once_with(selection, self.cache_file, {}, yes=False, refresh=True,
                                                selected_hosts=None)

    def test_selected_hosts_are_the_only_ones_checked_and_deployed(self):
        for local, host_args, expected in (
            ("local:msi-modern", ["nas"], ["nas"]),
            ("local:msi-modern", ["nas", "quicksilver", "nas"], ["nas", "quicksilver"]),
            ("local:nas.example", ["nas", "local"], ["local:nas.example"]),
        ):
            names = (local, "nas", "quicksilver")
            args = ["deploy-all.py", "hosts", "--yes"]
            for name in host_args:
                args.extend(("--host", name))
            self.cache_file.unlink(missing_ok=True)
            with (
                self.subTest(local=local, host_args=host_args),
                patch.object(sys, "argv", args),
                patch.object(cfg, "LOCAL", local),
                patch.object(cfg, "NIX_HOSTS", names),
                patch.object(cfg, "HOSTS", (*names, cfg.BC250_JOB)),
                patch.object(storage, "cache_file", return_value=self.cache_file),
                patch.object(repo, "clean_revision", return_value=REVISION),
                patch.object(repo, "prepare_publish"),
                patch.object(repo, "publish", return_value=REVISION) as publish,
                patch.object(targets, "live_status", return_value=("pending", "old")) as status,
                patch.object(hosts, "deploy_host", return_value=REVISION) as switch,
            ):
                self.assertEqual(deploy.main(), 0)
                self.assertEqual([call.args[0].name for call in status.call_args_list], expected)
                self.assertEqual([call.args[0] for call in switch.call_args_list], expected)
                publish.assert_called_once_with(REVISION)
                self.assertEqual(set(storage.load_cache(self.cache_file)), set(expected))

    def test_invalid_host_filters_are_rejected_before_deployment(self):
        for args in (["deploy", "--host", "nas"], ["hosts", "--host", "unknown-host"]):
            with (
                self.subTest(args=args),
                patch.object(sys, "argv", ["deploy-all.py", *args]),
                patch.object(sys, "stderr", new_callable=io.StringIO),
                patch.object(storage, "cache_file") as cache_file,
                self.assertRaises(SystemExit) as error,
            ):
                deploy.main()
            self.assertEqual(error.exception.code, 2)
            cache_file.assert_not_called()

    def test_local_deployment_uses_passwordless_update_to_latest_and_reports_running_revision(self):
        running = "b" * 40
        with (
            patch.object(repo, "check_revision"),
            patch.object(core, "run") as run,
            patch.object(core, "output", return_value=running) as output,
        ):
            self.assertEqual(hosts.deploy_host(cfg.LOCAL, REVISION), running)
        run.assert_called_with("sudo", "-n", "/run/current-system/sw/bin/update-to-latest.sh")
        output.assert_called_with(hosts.REVISION)

    def test_publish_uses_commit_id_rewritten_by_sign_on_push(self):
        signed = "b" * 40
        # No upstream changes; signing rewrote the ID but not the change or its tree.
        with (
            patch.object(repo, "clean_revision", side_effect=(REVISION, signed)),
            patch.object(repo, "jj", side_effect=("", "same-change", "same-change", "")),
            patch.object(repo, "revision_at", return_value=signed) as revision_at,
            patch.object(core, "run"),
        ):
            self.assertEqual(repo.publish(REVISION), signed)
        revision_at.assert_called_once_with("main@origin")

    def test_publish_rejects_rewritten_contents(self):
        with (
            patch.object(repo, "clean_revision", side_effect=(REVISION, "b" * 40)),
            patch.object(repo, "jj", side_effect=("", "same-change", "same-change", "M file")),
            patch.object(core, "run"),
        ):
            with self.assertRaisesRegex(core.DeployError, "contents changed while pushing"):
                repo.publish(REVISION)

    def test_publish_rejects_mismatched_remote_revision(self):
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "jj", return_value=""),
            patch.object(repo, "revision_at", return_value="b" * 40),
            patch.object(core, "run"),
        ):
            with self.assertRaisesRegex(core.DeployError, "does not match origin/main"):
                repo.publish(REVISION)

    def test_rebase_requires_new_plan_before_pushing(self):
        with (
            patch.object(repo, "check_revision"),
            patch.object(repo, "clean_revision", return_value="b" * 40),
            patch.object(repo, "jj", side_effect=("upstream changed", "", "")),
            patch.object(core, "confirm", return_value=True),
            patch.object(core, "run") as run,
        ):
            with self.assertRaisesRegex(core.DeployError, "review the new deployment plan"):
                repo.prepare_publish(REVISION)
        self.assertEqual([call.args[1] for call in run.call_args_list], ["git", "rebase"])

    def test_recovery_only_offered_for_known_release_or_key_changes(self):
        inputs = {"release": "26.11", "keys": "new", "destination": "bc250:new"}
        recovery = targets.Job("recovery", inputs, lambda: None)
        self.assertFalse(storage.offer_reason(recovery, None))
        self.assertFalse(storage.offer_reason(recovery, {"inputs": inputs}))
        self.assertFalse(storage.offer_reason(recovery, {"inputs": dict(inputs, destination="old")}))
        self.assertEqual(storage.offer_reason(recovery, {"inputs": dict(inputs, release="26.05")}),
                         "release")
        self.assertEqual(storage.offer_reason(recovery, {"inputs": dict(inputs, keys="old")}), "keys")

    def test_hosts_yes_deploys_only_pending_hosts(self):
        self.enterContext(patch.object(repo, "prepare_publish"))
        cache = {}
        def live(job, _entry):
            return ("deployed", "") if job.name == "quicksilver" else ("pending", "old")

        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "publish", return_value=REVISION),
            patch.object(sys.stdin, "isatty", return_value=False),
            patch.object(hosts, "deploy_host", return_value=REVISION) as host,
            patch.object(targets, "extra_job", side_effect=lambda name, _: targets.Job(
                name, {"system": "new"}, lambda: "files updated")) as extra,
            patch.object(targets, "live_status", side_effect=live),
        ):
            self.assertEqual(deploy.deploy("hosts", self.cache_file, cache, yes=True), 0)
        self.assertEqual([call.args[0] for call in host.call_args_list], list(cfg.NIX_HOSTS[:-1]))
        self.assertTrue(all(call.args[0] == cfg.BC250_JOB for call in extra.call_args_list))
        saved = storage.load_cache(self.cache_file)
        self.assertEqual(set(saved), set(cfg.HOSTS))
        self.assertEqual(saved, cache)
        self.assertNotIn("deployed_at", saved["quicksilver"])
        self.assertEqual(saved[cfg.BC250_JOB]["inputs"], {"system": "new"})
        for name in cfg.NIX_HOSTS[:-1]:
            entry = saved[name]
            self.assertEqual(entry["inputs"], {"revision": REVISION})
            self.assertRegex(entry["deployed_at"], r"^\d{4}-\d{2}-\d{2}T.*\+00:00$")

    def test_hosts_yes_deploys_nas_without_revision_reporter(self):
        probe = core.probe
        ssh = (*core.PROBE_SSH, "ilma4@nas.local")

        def fake_ssh_probe(*args):
            self.assertEqual(args[:-1], ssh)
            return probe("sh", "-c", args[-1])

        with (
            patch.object(hosts, "REVISION", str(self.home / "missing i4-revision")),
            patch.object(core, "probe", side_effect=fake_ssh_probe),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "prepare_publish"),
            patch.object(repo, "publish", return_value=REVISION),
            patch.object(hosts, "deploy_host", return_value=REVISION) as host,
        ):
            self.assertEqual(deploy.deploy(
                "hosts", self.cache_file, {}, yes=True, selected_hosts=("nas",),
            ), 0)
        host.assert_called_once_with("nas", REVISION)
        self.assertEqual(storage.load_cache(self.cache_file)["nas"]["inputs"], {"revision": REVISION})

    def test_live_quicksilver_treats_invalid_revision_as_pending_but_propagates_ssh_failure(self):
        job = targets.target_job("quicksilver", REVISION)
        with patch.object(hosts, "quicksilver_probe", return_value="invalid") as probe:
            self.assertEqual(targets.live_status(job, {}), (
                "pending", "active system did not report a valid Git revision",
            ))
            probe.side_effect = core.TargetUnavailable("Connection refused")
            with self.assertRaises(core.TargetUnavailable):
                targets.live_status(job, {})

    def test_nas_probe_falls_back_to_overlay_host(self):
        lan = (*core.PROBE_SSH, "ilma4@nas.local")
        overlay = (*core.PROBE_SSH, "ilma4@nas")
        with patch.object(core, "probe", side_effect=[
            core.TargetUnavailable("Connection refused"), SimpleNamespace(stdout=REVISION + "\n"),
        ]) as probe:
            self.assertEqual(hosts.nas_probe(hosts.REVISION), (overlay, REVISION))
        self.assertEqual([call.args for call in probe.call_args_list], [
            (*lan, hosts.REVISION), (*overlay, hosts.REVISION),
        ])

    def test_nas_deploy_reports_both_ssh_errors_without_switching(self):
        with (
            patch.object(core, "probe", side_effect=[
                core.TargetUnavailable("Permission denied"), core.TargetUnavailable("Connection refused"),
            ]),
            patch.object(core, "run") as run,
        ):
            with self.assertRaisesRegex(
                core.TargetUnavailable, r"nas\.local: Permission denied; nas: Connection refused",
            ):
                hosts.deploy_host("nas", REVISION)
        run.assert_not_called()

    def test_nas_waits_only_for_a_reachable_selected_builder(self):
        laptop = "local:msi-modern"
        jobs = [targets.Job(name, {}, lambda: None) for name in (laptop, "nas")]
        for reachable in (True, False):
            with (
                self.subTest(reachable=reachable),
                patch.object(cfg, "LOCAL", laptop),
                patch.object(cfg, "NIX_HOSTS", (laptop, "nas")),
                patch.object(repo, "prepare_publish"),
                patch.object(hosts, "nas_uses_laptop", return_value=reachable),
                patch.object(deploy, "multiplex", return_value={}) as mux,
            ):
                deploy.execute_plan(jobs, REVISION, self.cache_file, {}, [], self.home)
                deps = mux.call_args.args[1]
                self.assertEqual(deps["nas"], [deploy.PUSH, laptop] if reachable else [deploy.PUSH])

    def test_device_file_changed_after_review_is_not_modified(self):
        old, new = device_key(b"a"), device_key(b"b")
        with (
            patch.object(ssh_keys, "live_authorized_keys", side_effect=[old, new]),
            patch.object(core, "confirm", return_value=True),
            patch.object(core, "run") as run,
            patch.object(ssh_keys, "replace_authorized_keys") as replace,
        ):
            review = ssh_keys.review_keys("bc250-keys", "bc250", {new: ""}, protected={})
            with self.assertRaisesRegex(core.DeployError, "changed since review"):
                ssh_keys.deploy_keys("bc250-keys", "bc250", None, {new: ""}, review, protected={})
        run.assert_not_called()
        replace.assert_not_called()

    def test_key_aggregate_commands_select_only_their_own_action(self):
        for selection, names in (
            ("keys", ("bc250-keys", "keenetic-keys", "hetzner-keys", "github-keys")),
            ("keys-remove-extra", ("bc250-keys-remove-extra", "keenetic-keys-remove-extra",
                                   "hetzner-keys-remove-extra", "github-keys-remove-extra")),
        ):
            with (
                self.subTest(selection=selection),
                patch.object(repo, "clean_revision", return_value=REVISION),
                patch.object(targets, "extra_job", side_effect=lambda name, _: targets.Job(name, {})),
                patch.object(deploy, "execute_plan", return_value=0) as execute,
            ):
                deploy.deploy_targets(selection, self.cache_file, {}, False, [])
                self.assertEqual(tuple(job.name for job in execute.call_args.args[0]), names)

    def test_explicit_key_plans_share_nix_evaluations_within_each_plan(self):
        values = {
            "main-pub-keys": [device_key(b"a")],
            "protected-ssh-keys": {},
            "github-pub-keys": [device_key(b"b")],
        }
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(core, "output", side_effect=lambda *args: json.dumps(values[args[-1]])) as output,
            patch.object(deploy, "execute_plan", return_value=0) as execute,
        ):
            for selection, names in (("keys", None), ("deploy", cfg.KEY_JOBS)):
                with self.subTest(selection=selection):
                    output.reset_mock()
                    self.assertEqual(deploy.deploy_targets(
                        selection, self.cache_file, {}, False, [], names=names,
                    ), 0)
                    jobs = execute.call_args.args[0]
                    self.assertEqual(tuple(job.name for job in jobs), cfg.KEY_JOBS)
                    self.assertCountEqual([call.args[-1] for call in output.call_args_list], values.keys())
                    self.assertEqual(jobs[0].desired["keys"], ssh_keys.key_fingerprint(values["main-pub-keys"]))
                    values["main-pub-keys"] = [device_key(b"c")]

    def test_expand_targets_groups_leaves_aliases_and_dedup(self):
        local = "local:msi-modern.example"
        nix_hosts = (local, "nas", "quicksilver")
        audit = ("nas-zed", f"{local}-zed", f"{local}-pi")
        with (
            patch.object(cfg, "LOCAL", local),
            patch.object(cfg, "NIX_HOSTS", nix_hosts),
            patch.object(cfg, "HOSTS", (*nix_hosts, cfg.BC250_JOB)),
            patch.object(inventory, "local_output", return_value="msi-modern"),
            patch.object(inventory, "audit_targets", return_value=audit),
        ):
            self.assertEqual(deploy.expand_targets(("keys",)), cfg.KEY_JOBS)
            self.assertEqual(deploy.expand_targets(("keys-remove-extra",)), tuple(cfg.KEY_CLEANUP_JOBS))
            self.assertEqual(deploy.expand_targets(("hosts",)), cfg.HOSTS)
            self.assertEqual(deploy.expand_targets(("zed",)), audit[:2])
            self.assertEqual(deploy.expand_targets(("all",)), (*cfg.HOSTS, *cfg.EXTRAS, *audit))
            self.assertEqual(
                deploy.expand_targets(("nas", "keys", "bc250.keys", "bc250-keys", "local", "msi-modern")),
                ("nas", "nas-zed", *cfg.KEY_JOBS, local, f"{local}-zed", f"{local}-pi"),
            )
            self.assertEqual(deploy.expand_targets(("local.pi", "msi-modern", "msi-modern.config")),
                             (f"{local}-pi", local, f"{local}-zed"))
            self.assertEqual(deploy.expand_targets(("bc250",)),
                             ("bc250", "bc250-keys", "bc250-keys-remove-extra", "recovery"))
        with self.assertRaisesRegex(ValueError, "unknown deployment target: bogus"):
            deploy.expand_targets(("bogus",))

    def test_expand_targets_rejects_group_cycles(self):
        with (
            patch.object(deploy, "target_catalog", return_value=({}, {"a": ["b"], "b": ["a"]})),
            self.assertRaisesRegex(ValueError, "cyclic deployment group: a -> b -> a"),
        ):
            deploy.expand_targets(("a",))

    def test_local_alias_and_host_group_share_the_same_config(self):
        local = "local:MacBook.example"
        with (
            patch.object(cfg, "LOCAL", local),
            patch.object(cfg, "NIX_HOSTS", (local, "nas", "quicksilver")),
            patch.object(cfg, "HOSTS", (local, "nas", "quicksilver", "bc250")),
            patch.object(inventory, "local_output", return_value="quicksilver"),
            patch.object(inventory, "audit_targets", return_value=(f"{local}-pi",)),
        ):
            self.assertEqual(deploy.expand_targets(("quicksilver", "local", "MacBook.config")),
                             (local, f"{local}-pi"))
            self.assertEqual(deploy.expand_targets(("hosts",)), (local, "nas", "bc250"))

    def test_status_host_group_prints_cached_audit_details(self):
        local = "local:msi-modern"
        cache = {}
        for job, state, detail in ((local, "deployed", "running"),
                                   (f"{local}-zed", "reported", "1 unmanaged item\nLanguage servers: ruff"),
                                   (f"{local}-pi", "reported", "1 unmanaged item\nExtensions: extra.ts")):
            storage.record_observation(self.cache_file, cache, targets.Job(job, {"revision": REVISION}), state, detail)
        with (
            patch.object(cfg, "LOCAL", local),
            patch.object(cfg, "NIX_HOSTS", (local, "nas", "quicksilver")),
            patch.object(cfg, "HOSTS", (local, "nas", "quicksilver", "bc250")),
            patch.object(inventory, "local_output", return_value="msi-modern"),
            patch.object(inventory, "audit_targets", return_value=(f"{local}-zed", f"{local}-pi")),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "live_status") as live,
        ):
            for selector, present, absent in (
                ("msi-modern", ("running", "Language servers: ruff", "Extensions: extra.ts"), "nas.config"),
                ("msi-modern.pi", ("Extensions: extra.ts",), "Language servers: ruff"),
                ("msi-modern.config", ("running",), "unmanaged item"),
            ):
                with (
                    self.subTest(selector=selector),
                    patch.object(sys, "argv", ["deploy-all.py", "status", selector]),
                    patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
                ):
                    self.assertEqual(deploy.main(), 0)
                    for detail in present:
                        self.assertIn(detail, stdout.getvalue())
                    self.assertNotIn(absent, stdout.getvalue())
            live.assert_not_called()

    def test_main_forwards_named_targets_to_deploy_and_status(self):
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        with (
            patch.object(sys, "argv", ["deploy-all.py", "deploy", "nas", "keys"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(deploy, "deploy", return_value=0) as rollout,
        ):
            self.assertEqual(deploy.main(), 0)
        rollout.assert_called_once_with("deploy", self.cache_file, {}, yes=False, refresh=False,
                                        selected_hosts=None, names=("nas", *cfg.KEY_JOBS))
        with (
            patch.object(sys, "argv", ["deploy-all.py", "status", "nas"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(storage, "load_cache", return_value={}),
            patch.object(deploy, "show_status", return_value=0) as status,
        ):
            self.assertEqual(deploy.main(), 0)
        status.assert_called_once_with(self.cache_file, {}, names=("nas",))
        with (
            patch.object(sys, "argv", ["deploy-all.py", "status", "--refresh", "zed"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(inventory, "audit_targets", return_value=("nas-zed",)),
            patch.object(deploy, "show_status", return_value=0) as status,
        ):
            self.assertEqual(deploy.main(), 0)
        status.assert_called_once_with(self.cache_file, {}, refresh=True, names=("nas-zed",))
        with (
            patch.object(sys, "argv", ["deploy-all.py", "nas"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(deploy, "deploy", return_value=0) as rollout,
        ):
            self.assertEqual(deploy.main(), 0)
        rollout.assert_called_once_with("nas", self.cache_file, {}, yes=False, refresh=False,
                                        selected_hosts=None, names=("nas",))

    def test_deploy_targets_named_extras_skip_preflight(self):
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(targets, "extra_job", side_effect=lambda name, _: targets.Job(name, {})),
            patch.object(deploy, "deployment_plan") as plan,
            patch.object(deploy, "execute_plan", return_value=0) as execute,
        ):
            deploy.deploy_targets("deploy", self.cache_file, {}, False, [], names=("tailscale", "kindle"))
        plan.assert_not_called()
        self.assertEqual(tuple(job.name for job in execute.call_args.args[0]), ("tailscale", "kindle"))

    def test_non_interactive_extra_group_omits_implicit_key_cleanup(self):
        with (
            patch.object(sys, "argv", ["deploy-all.py", "deploy", "hetzner", "--non-interactive", "--yes"]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "check_revision"),
            patch.object(targets, "extra_job", side_effect=lambda name, _: targets.Job(name, {})),
            patch.object(deploy, "execute_plan", return_value=0) as execute,
        ):
            self.assertEqual(deploy.main(), 0)
        self.assertEqual(tuple(job.name for job in execute.call_args.args[0]), ("hetzner-keys",))

    def test_named_host_uses_preflight_with_or_without_deploy_mode(self):
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        for args, expected in (
            (["quicksilver"], ["quicksilver"]),
            (["deploy", "quicksilver"], ["quicksilver"]),
            (["tailscale", "quicksilver"], ["tailscale", "quicksilver"]),
        ):
            with (
                self.subTest(args=args),
                patch.object(sys, "argv", ["deploy-all.py", *args]),
                patch.object(cfg, "LOCAL", "local:msi-modern"),
                patch.object(storage, "cache_file", return_value=self.cache_file),
                patch.object(repo, "clean_revision", return_value=REVISION),
                patch.object(deploy, "deployment_plan", return_value=[]) as plan,
            ):
                self.assertEqual(deploy.main(), 0)
                plan.assert_called_once()
                self.assertEqual(plan.call_args.args[0], expected)

    def test_show_status_with_names_only_reports_those_targets(self):
        with (
            patch.object(repo, "working_copy", return_value=(REVISION, True)),
            patch.object(targets, "target_job", side_effect=lambda name, _: targets.Job(name, {}, lambda: None)),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, names=("nas",)), 0)
        self.assertIn("nas", stdout.getvalue())
        self.assertIn("Working copy is dirty", stdout.getvalue())
        self.assertNotIn("tailscale", stdout.getvalue())

    def test_device_cleanup_waits_for_add_and_keeps_unapproved_duplicates(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        # As in ADD_KEYS, adding a key can terminate a previously unterminated line.
        original = f"# comment\n{extra}\n{extra}"
        current = original

        def append(*args, input, **kwargs):
            nonlocal current
            current += "\n" + input

        with (
            patch.object(ssh_keys, "public_keys", return_value={desired: ""}),
            patch.object(ssh_keys, "protected_keys", return_value={}),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(ssh_keys, "live_authorized_keys", side_effect=lambda name: current),
            patch.object(core, "confirm", side_effect=(True, False)) as confirm,
            patch.object(core, "run", side_effect=append) as run,
            patch.object(ssh_keys, "replace_authorized_keys") as replace,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            add = targets.extra_job("bc250-keys", REVISION)
            cleanup = targets.extra_job("bc250-keys-remove-extra", REVISION)
            # Reverse input order to ensure ordering comes from the dependency.
            self.assertEqual(deploy.execute_plan(
                [cleanup, add], REVISION, self.cache_file, {}, [], self.home,
            ), 0)
        self.assertEqual(deploy.multiplex.call_args.args[1], {cleanup.name: [add.name], add.name: []})
        self.assertEqual(confirm.call_count, 2)
        self.assertEqual(run.call_args.kwargs["input"], f"{desired}\n")
        replace.assert_called_once_with("bc250-keys", cfg.BC250, None, current, f"# comment\n{extra}\n{desired}\n")
        self.assertEqual(set(storage.load_cache(self.cache_file)), {add.name, cleanup.name})

    def test_device_cleanup_refuses_missing_configured_keys_or_changed_extras(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        for before_apply, error in (
            (f"{extra}\n", "Could not verify the configured keys"),
            (f"{desired}\n{extra} updated comment\n", "changed since review"),
        ):
            with (
                self.subTest(error=error),
                patch.object(ssh_keys, "live_authorized_keys", side_effect=[f"{desired}\n{extra}\n", before_apply]),
                patch.object(core, "confirm", return_value=True),
                patch.object(ssh_keys, "replace_authorized_keys") as replace,
            ):
                review = ssh_keys.review_keys("bc250-keys", "bc250", {desired: ""}, protected={}, remove_extra=True)
                with self.assertRaisesRegex(core.DeployError, error):
                    ssh_keys.remove_extra_keys("bc250-keys", "bc250", None, {desired: ""}, review, protected={})
                replace.assert_not_called()

    def test_deploy_schedules_parallel_checks_then_approved_jobs(self):
        events = []

        def fake_extra(name, _revision):
            return targets.Job(name, {"keys": "new"}, lambda: events.append(("apply", name)))

        def live(job, _entry, *, read_keys=None):
            events.append(("check", job.name))
            return ("unknown", "unreachable") if job.name == "quicksilver" else ("pending", "old")

        def approve(question, *, default):
            self.assertEqual(default, question.startswith("Deploy ") and question != "Deploy recovery?")
            if question.startswith("Review extra keys"):
                name = question.split()[4] + "-keys-remove-extra"
                events.append(("ask", name))
                return False
            name = question.removeprefix("Deploy ").removesuffix("?")
            events.append(("ask", name))
            return name in ("nas", "keenetic-keys")

        def publish(revision):
            self.assertEqual(revision, REVISION)
            events.append(("push", "main"))
            return REVISION

        def host(name, _revision):
            events.append(("apply", name))
            return REVISION

        with (
            patch.object(repo, "prepare_publish"),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "publish", side_effect=publish),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(hosts, "deploy_host", side_effect=host),
            patch.object(targets, "extra_job", side_effect=fake_extra),
            patch.object(targets, "live_status", side_effect=live),
            patch.object(core, "confirm", side_effect=approve),
        ):
            self.assertEqual(deploy.deploy("deploy", self.cache_file, {}), 0)
        checks_run, apply_run = deploy.multiplex.call_args_list
        self.assertEqual(checks_run.args[1], {name: [] for name in (*cfg.HOSTS, *cfg.EXTRAS)})
        self.assertEqual(apply_run.args[1], {deploy.PUSH: [], "nas": [deploy.PUSH], "keenetic-keys": [deploy.PUSH]})
        checks = [("check", name) for name in (*cfg.HOSTS, *cfg.EXTRAS)]
        prompts = [("ask", name) for name in (*cfg.HOSTS, *cfg.EXTRAS[:-1]) if name != "quicksilver"]
        self.assertEqual(events, [*checks, *prompts, ("push", "main"),
                                  ("apply", "nas"), ("apply", "keenetic-keys")])

    def test_explicit_bc250_deploys_without_nix_or_push(self):
        response = SimpleNamespace(stdout='{"updated": 1, "backup": null}')
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "publish") as publish,
            patch.object(ssh_keys, "public_keys") as keys,
            patch.object(core, "probe", return_value=response) as ssh,
        ):
            self.assertEqual(deploy.deploy("bc250", self.cache_file, {}), 0)
        publish.assert_not_called()
        keys.assert_not_called()
        system, home = ssh.call_args_list
        self.assertEqual(system.args[:-1], (*core.PROBE_SSH, "--", cfg.BC250))
        self.assertEqual(home.args[:-1], system.args[:-1])
        self.assertEqual(shlex.split(system.args[-1])[:5], ["sudo", "-n", "/usr/bin/python", "-I", "-c"])
        self.assertEqual(shlex.split(home.args[-1])[:3], ["/usr/bin/python", "-I", "-c"])
        self.assertEqual(shlex.split(system.args[-1])[-2:], ["apply", "system"])
        self.assertEqual(shlex.split(home.args[-1])[-2:], ["apply", "home"])
        receiver = (core.ROOT / "hosts/bc250/receive.py").read_text()
        system_source, system_payload = system.kwargs["input"].split("\n", 1)
        home_source, home_payload = home.kwargs["input"].split("\n", 1)
        self.assertEqual(json.loads(system_source), receiver)
        self.assertEqual(json.loads(home_source), receiver)
        files = json.loads(system_payload)["files"]
        packages = json.loads(system_payload)["packages"]
        self.assertEqual(set(packages), {"wlroots0.20-shared-blend", "gamescope-dmabuf-extent",
                                         "winewayland-solid-window"})
        self.assertEqual(set(packages["wlroots0.20-shared-blend"]),
                         {"PKGBUILD", "wlroots-shared-blend.patch", "wlroots-readback-cache.patch",
                          "wlroots-swapchain-log.patch", "wlroots-fsr.patch",
                          "wlroots-fsr-direct.patch"})
        self.assertEqual(set(packages["gamescope-dmabuf-extent"]), {"PKGBUILD", "wayland-dmabuf-extent.patch"})
        self.assertEqual(set(packages["winewayland-solid-window"]), {"PKGBUILD", "solid-window.patch"})
        self.assertEqual(files["etc/systemd/zram-generator.conf"], {"link": "/dev/null"})
        units = "etc/systemd/system"
        governor = "cyan-skillfish-governor.service"
        self.assertEqual(files[f"{units}/default.target.wants/{governor}"],
                         {"link": f"/usr/lib/systemd/system/{governor}"})
        drop_in = files[f"{units}/{governor}.d/local.conf"]
        self.assertIn(b"Conflicts=cyan-skillfish-governor-smu.service",
                      base64.b64decode(drop_in["data"]))
        self.assertIn(b"[bc250-cachyos]", base64.b64decode(files["etc/pacman.conf"]["data"]))
        home_files = json.loads(home_payload)["files"]
        launcher = base64.b64decode(home_files[".local/bin/sekiro.sh"]["data"])
        self.assertNotIn(b"gamescope", launcher)
        self.assertIn(b'wine ./sekiro.exe', launcher)
        self.assertIn(b'/usr/lib/winewayland-solid-window/$(wine --version)/winewayland.so', launcher)
        self.assertIn(b'bwrap --dev-bind / / --ro-bind "$driver" "$stock"', launcher)
        self.assertIn(b'WAYLAND_DISPLAY', launcher)
        self.assertIn(b'unset DISPLAY', launcher)
        self.assertNotIn(b'export DISPLAY=', launcher)
        self.assertNotIn(b'swaymsg', launcher)
        self.assertIn(b'WLR_VK_FSR=1', base64.b64decode(home_files[".config/fish/config.fish"]["data"]))
        self.assertIn(b'WLR_VK_FSR_DIRECT=1', base64.b64decode(home_files[".config/fish/config.fish"]["data"]))
        self.assertNotIn(b"VK_IMPLICIT_LAYER_PATH", launcher)
        self.assertEqual(home_files[".config/sway/status.sh"]["mode"], 0o755)
        profile = ".local/share/color/icc/Dell_U2725QE_DisplayP3_v2.icm"
        self.assertEqual(home_files[profile]["mode"], 0o600)
        archive = core.ROOT / "hosts/msi-modern" / f"{Path(profile).name}.xz"
        self.assertEqual(base64.b64decode(home_files[profile]["data"]),
                         lzma.decompress(archive.read_bytes()))
        entry = storage.load_cache(self.cache_file)["bc250"]
        self.assertEqual(entry["source_revision"], REVISION)
        self.assertEqual(entry["inputs"]["home"], core.sha256(home_payload.encode()))

    def test_bc250_streams_large_receiver_and_payload_with_short_ssh_command(self):
        receiver = "# 漢字 ' \\ " + "x" * 16000 + "\n" + (
            "import json, sys\n"
            "if __name__ == '__main__':\n"
            "    print(json.dumps([sys.argv[1:], json.load(sys.stdin)]))\n"
        )
        payload = {"data": "y" * 16000}

        def ssh(*args, input, timeout):
            command = args[-1]
            self.assertLess(len(command.encode()), 1024)
            python, *argv = shlex.split(command)
            self.assertEqual(python, "/usr/bin/python")
            return subprocess.run([sys.executable, *argv], input=input, text=True,
                                  capture_output=True, check=True, timeout=timeout)

        with patch.object(core, "probe", side_effect=ssh):
            self.assertEqual(bc250.bc250_request("check", "home", receiver, json.dumps(payload)),
                             [["check", "home"], payload])

    def test_bc250_live_status_checks_both_file_trees(self):
        payloads = {"system": '{"files":{"etc/test":{}}}', "home": '{"files":{".config/sway/config":{}}}'}
        checks = {
            "system": {"drift": ["/etc/test"], "inactive": [], "packages": []},
            "home": {"drift": ["/home/ilma4/.config/sway/config"], "inactive": [], "packages": []},
        }
        with (
            patch.object(bc250, "bc250_bundle", return_value=("receiver", payloads)),
            patch.object(core, "probe", return_value=SimpleNamespace(stdout=json.dumps(checks))) as probe,
        ):
            self.assertEqual(targets.live_status(targets.Job(cfg.BC250_JOB, {}), {}), (
                "pending", "2 file(s) differ: /etc/test, /home/ilma4/.config/sway/config",
            ))
        probe.assert_called_once()
        self.assertEqual(probe.call_args.args[:-1], (*core.PROBE_SSH, "--", cfg.BC250))
        self.assertEqual(shlex.split(probe.call_args.args[-1])[-2:], [
            bc250.receiver_command("check", "system"), bc250.receiver_command("check", "home"),
        ])
        self.assertEqual(probe.call_args.kwargs["input"].splitlines(),
                         [json.dumps("receiver"), payloads["system"], payloads["home"]])

    def test_bc250_package_drift_is_pending_without_file_changes(self):
        with patch.object(bc250, "bc250_checks", return_value={
            "system": {"drift": [], "inactive": [], "packages": ["gamescope-dmabuf-extent"]},
            "home": {"drift": [], "inactive": [], "packages": []},
        }):
            self.assertEqual(bc250.live_bc250(), ("pending", "packages: gamescope-dmabuf-extent"))

    def test_bc250_inactive_governor_is_pending_without_file_drift(self):
        with patch.object(bc250, "bc250_checks", return_value={
            "system": {"drift": [], "inactive": ["cyan-skillfish-governor.service"], "packages": []},
            "home": {"drift": [], "inactive": [], "packages": []},
        }):
            self.assertEqual(bc250.live_bc250(), (
                "pending", "inactive: cyan-skillfish-governor.service",
            ))

    def test_kindle_foot_terminfo_source_strips_infocmp_header(self):
        with patch.object(core, "output",
                          return_value="# Reconstructed via infocmp from file: /nix/store/x/f/foot\n"
                                       "foot|foot terminal emulator,\n\tam,") as output:
            self.assertEqual(kindle.foot_terminfo_source(), "foot|foot terminal emulator,\n\tam,\n")
        output.assert_called_once_with("infocmp", "-1", "foot")

    def test_kindle_foot_terminfo_source_rejects_unexpected_entry(self):
        with patch.object(core, "output", return_value="linux|linux console,"):
            with self.assertRaisesRegex(core.DeployError, "does not describe a foot"):
                kindle.foot_terminfo_source()

    def test_kindle_job_desired_hashes_keys_terminfo_and_rss(self):
        keys = {device_key(b"a"): "", device_key(b"b"): "comment"}
        with (patch.object(ssh_keys, "public_keys", return_value=keys),
              patch.object(kindle, "foot_terminfo_source", return_value="foot|..."),
              patch.object(kindle, "rss_config_text", return_value="return {}\n")):
            job = targets.extra_job("kindle", REVISION)
        self.assertEqual(job.desired, {
            "keys": ssh_keys.key_fingerprint(keys),
            "terminfo": core.sha256(b"foot|..."),
            "rss": core.sha256(b"return {}\n"),
            "destination": f"{cfg.KINDLE}:{cfg.KINDLE_PORT}",
        })
        self.assertIn("kindle", cfg.EXTRAS)
        self.assertEqual(cfg.TARGET_GROUPS["kindle"], ("kindle", "config"))

    def test_kindle_live_status_reports_missing_keys_terminfo_and_rss(self):
        keys = {device_key(b"a"): "", device_key(b"b"): ""}
        with (patch.object(ssh_keys, "public_keys", return_value=keys),
              patch.object(kindle, "foot_terminfo_source", return_value="foot|..."),
              patch.object(kindle, "rss_config_text", return_value="return {}\n"),
              patch.object(kindle, "live_authorized_keys", return_value=device_key(b"a") + "\n"),
              patch.object(kindle, "terminfo_matches", return_value=False),
              patch.object(kindle, "rss_matches", return_value=False) as rss):
            self.assertEqual(targets.live_status(targets.Job("kindle", {}), {}), (
                "pending", "1 SSH key(s) missing from KOReader; "
                           "foot terminfo missing or differs from the local entry; "
                           "RSS feed config missing or differs from the deployment script",
            ))
        rss.assert_called_once_with("return {}\n")
        with (patch.object(ssh_keys, "public_keys", return_value=keys),
              patch.object(kindle, "foot_terminfo_source", return_value="foot|..."),
              patch.object(kindle, "rss_config_text", return_value="return {}\n"),
              patch.object(kindle, "live_authorized_keys",
                           return_value="\n".join(keys) + "\n"),
              patch.object(kindle, "terminfo_matches", return_value=True),
              patch.object(kindle, "rss_matches", return_value=True)):
            self.assertEqual(targets.live_status(targets.Job("kindle", {}), {}), ("deployed", ""))

    def test_kindle_terminfo_matches_compares_remote_hashes(self):
        for stdout, expected in (("expected abc\nactual abc\n", True),
                                 ("expected abc\nactual def\n", False),
                                 ("expected abc\nactual missing\n", False)):
            with (self.subTest(stdout=stdout),
                  patch.object(core, "probe", return_value=SimpleNamespace(stdout=stdout)) as probe):
                self.assertIs(kindle.terminfo_matches("foot|..."), expected)
            self.assertEqual(probe.call_args.kwargs["input"], "foot|...")
        with patch.object(core, "probe", return_value=SimpleNamespace(stdout="garbage\n")):
            with self.assertRaisesRegex(core.DeployError, "Unexpected terminfo check"):
                kindle.terminfo_matches("foot|...")

    def test_kindle_deploy_adds_only_missing_keys_to_koreader(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        with (patch.object(kindle, "live_authorized_keys", return_value=f"{extra}\n"),
              patch.object(core, "run") as run):
            self.assertEqual(kindle.deploy_kindle_keys({desired: ""}), 1)
        self.assertEqual(run.call_args.args[:len(core.STRICT_SSH) + 4],
                         (*core.STRICT_SSH, "-p", cfg.KINDLE_PORT, "--", cfg.KINDLE))
        self.assertIn('/mnt/us/koreader/settings/SSH"', run.call_args.args[-1])
        self.assertEqual(run.call_args.kwargs["input"], desired + "\n")

    def test_kindle_deploy_installs_keys_terminfo_and_rss(self):
        with (patch.object(kindle, "deploy_kindle_keys", return_value=2) as keys,
              patch.object(kindle, "deploy_kindle_terminfo") as terminfo,
              patch.object(kindle, "deploy_kindle_rss", return_value=True) as rss):
            self.assertEqual(kindle.deploy_kindle({"k": ""}, "foot|...", "return {}\n"),
                             "added 2 SSH key(s) to KOReader, installed foot terminfo, updated")
        keys.assert_called_once_with({"k": ""})
        terminfo.assert_called_once_with("foot|...")
        rss.assert_called_once_with("return {}\n")

    def test_explicit_kindle_deploys_without_push(self):
        job = targets.Job("kindle", {"keys": "new"}, lambda: "deployed")
        with (patch.object(repo, "clean_revision", return_value=REVISION),
              patch.object(repo, "publish") as publish,
              patch.object(targets, "extra_job", return_value=job) as extra,
              patch.object(deploy, "execute_plan", return_value=0) as execute):
            self.assertEqual(deploy.deploy("kindle", self.cache_file, {}), 0)
        extra.assert_called_once_with("kindle", REVISION)
        self.assertEqual(execute.call_args.args[0], [job])
        publish.assert_not_called()

    def test_all_declined_or_noninteractive_never_pushes(self):
        for interactive in (True, False):
            with (
                patch.object(repo, "clean_revision", return_value=REVISION),
                patch.object(repo, "publish") as publish,
                patch.object(sys.stdin, "isatty", return_value=interactive),
                patch.object(targets, "live_status", return_value=("pending", "old")),
                patch.object(core, "confirm", return_value=False),
                patch.object(deploy, "apply_job") as apply,
            ):
                if interactive:
                    self.assertEqual(deploy.deploy("hosts", self.cache_file, {}), 0)
                else:
                    with self.assertRaisesRegex(core.DeployError, "Use a terminal"):
                        deploy.deploy("hosts", self.cache_file, {})
            publish.assert_not_called()
            apply.assert_not_called()

    def test_non_interactive_rejects_unapproved_apply_and_explicit_key_removal(self):
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        cases = ((["deploy", "kindle"], "require --yes"),
                 (["deploy", "all", "keys-remove-extra", "--yes"], "per-key approval"),
                 (["deploy", "bc250.keys-remove-extra", "--yes"], "per-key approval"),
                 (["bc250-keys-remove-extra", "--yes"], "per-key approval"))
        for args, message in cases:
            with (self.subTest(args=args), patch.object(sys, "argv", ["deploy-all.py", "--non-interactive", *args]),
                  patch.object(sys, "stderr", new_callable=io.StringIO) as stderr,
                  patch.object(storage, "cache_file") as cache, self.assertRaises(SystemExit) as error):
                deploy.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn(message, stderr.getvalue())
            cache.assert_not_called()

    def test_non_interactive_is_detected_from_either_stream(self):
        for stdin_tty, stdout_tty in ((True, True), (True, False), (False, True), (False, False)):
            for yes in (True, False):
                args = ["deploy-all.py", "deploy", "kindle", *(["--yes"] if yes else [])]
                batch = not (stdin_tty and stdout_tty)
                with (self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty, yes=yes),
                      patch.object(sys, "argv", args), patch.object(sys.stdin, "isatty", return_value=stdin_tty),
                      patch.object(sys.stdout, "isatty", return_value=stdout_tty),
                      patch.object(sys, "stderr", new_callable=io.StringIO) as stderr,
                      patch.object(deploy, "run_command", side_effect=lambda *args: core.non_interactive.get()) as run):
                    if batch and not yes:
                        with self.assertRaises(SystemExit) as error:
                            deploy.main()
                        self.assertEqual(error.exception.code, 2)
                        self.assertIn("require --yes", stderr.getvalue())
                        run.assert_not_called()
                    else:
                        self.assertIs(deploy.main(), batch)
                        run.assert_called_once()

    def test_non_interactive_status_refresh_needs_no_approval(self):
        name = "bc250-keys-remove-extra"
        args = ["deploy-all.py", "status", "--refresh", name]
        with (patch.object(sys, "argv", args), patch.object(storage, "cache_file", return_value=self.cache_file),
              patch.object(repo, "working_copy", return_value=(REVISION, False)),
              patch.object(targets, "target_job", return_value=targets.Job(name, {})),
              patch.object(targets, "live_status", return_value=("pending", "extras found")),
              patch.object(deploy, "apply_job") as apply,
              patch.object(sys, "stdout", new_callable=io.StringIO) as stdout):
            self.assertEqual(deploy.main(), 0)
        self.assertIn("extras found", stdout.getvalue())
        self.assertTrue(deploy.multiplex.call_args.kwargs["plain"])
        apply.assert_not_called()

    def test_non_interactive_checks_skip_cleanup_and_report_unavailable(self):
        args = ["deploy-all.py", "deploy", "all", "--non-interactive", "--yes"]

        def live(job, _entry, **kwargs):
            self.assertTrue(core.non_interactive.get())
            if job.name == "nas":
                return "unavailable", "offline"
            return ("pending", "old") if job.name == "bc250" else ("deployed", "")

        with (patch.object(sys, "argv", args), patch.object(storage, "cache_file", return_value=self.cache_file),
              patch.object(repo, "clean_revision", return_value=REVISION),
              patch.object(targets, "target_job", side_effect=lambda name, _: targets.Job(name, {})),
              patch.object(targets, "live_status", side_effect=live), patch.object(deploy, "apply_job") as apply,
              patch.object(core, "confirm", side_effect=AssertionError("unexpected prompt")),
              patch.object(sys, "stdout", new_callable=io.StringIO) as stdout):
            apply.return_value = "updated"
            self.assertEqual(deploy.main(), 1)
        self.assertIn("offline", stdout.getvalue())
        self.assertEqual(apply.call_args.args[0], "bc250")
        checks, rollout = deploy.multiplex.call_args_list
        self.assertTrue(checks.kwargs["plain"] and rollout.kwargs["plain"])
        self.assertFalse(set(checks.args[1]) & cfg.KEY_CLEANUP_JOBS.keys())
        self.assertFalse(core.non_interactive.get())

    def test_non_interactive_uses_saved_tailscale_plan_without_prompting(self):
        args = ["deploy-all.py", "deploy", "tailscale", "--non-interactive", "--yes"]
        with (patch.object(sys, "argv", args), patch.object(storage, "cache_file", return_value=self.cache_file),
              patch.object(repo, "clean_revision", return_value=REVISION),
              patch.object(targets, "extra_job", return_value=targets.Job("tailscale", {})),
              patch.object(tailscale, "terraform_command", return_value=("terraform-wrapper", "save-plan")),
              patch.object(core, "run") as run, patch.object(deploy, "apply_job", return_value="applied") as apply,
              patch.object(core, "confirm", side_effect=AssertionError("unexpected prompt"))):
            self.assertEqual(deploy.main(), 0)
        self.assertEqual(apply.call_args.args[-1], {"plan": run.call_args.args[-1]})
        self.assertEqual(Path(run.call_args.args[-1]).name, "terraform.plan")

    def test_non_interactive_preserves_command_input_and_disables_prompts(self):
        token = core.non_interactive.set(True)
        self.addCleanup(core.non_interactive.reset, token)
        with patch.object(core.subprocess, "run") as run:
            core.run("ssh", "host", "command", stdin=123, env={"CUSTOM": "1"})
            self.assertEqual(run.call_args.args[0], ("ssh", "-o", "BatchMode=yes", "host", "command"))
            self.assertEqual(run.call_args.kwargs["stdin"], 123)
            env = run.call_args.kwargs["env"]
            self.assertEqual((env["CUSTOM"], env["GIT_TERMINAL_PROMPT"], env["SSH_ASKPASS_REQUIRE"]),
                             ("1", "0", "never"))
            core.run("ssh", "host", "command", input=b"payload")
            self.assertNotIn("stdin", run.call_args.kwargs)
            core.run("jj", "git", "fetch")
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_non_interactive_does_not_rebase(self):
        token = core.non_interactive.set(True)
        self.addCleanup(core.non_interactive.reset, token)
        with (patch.object(repo, "check_revision"), patch.object(repo, "jj", return_value="upstream changed"),
              patch.object(core, "run") as run, patch.object(core, "confirm", side_effect=AssertionError)):
            with self.assertRaisesRegex(core.DeployError, "Rebase onto origin/main separately"):
                repo.prepare_publish(REVISION)
        run.assert_called_once_with("jj", "git", "fetch", "--remote", "origin", "--branch", "main")

    def test_selecting_only_an_extra_does_not_push(self):
        extra = targets.Job("keenetic-keys", {"keys": "desired"}, lambda: None)
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(deploy, "deployment_plan", return_value=[extra]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(core, "confirm", return_value=True),
            patch.object(repo, "publish") as publish,
            patch.object(deploy, "apply_job", return_value="updated") as apply,
        ):
            cache = {}
            self.assertEqual(deploy.deploy(None, self.cache_file, cache), 0)
        publish.assert_not_called()
        apply.assert_called_once()
        self.assertEqual(apply.call_args.args, (extra.name, extra.desired, REVISION, self.cache_file, cache, None))

    def test_selected_github_keys_are_deployed_before_publishing_hosts(self):
        self.enterContext(patch.object(repo, "prepare_publish"))
        events = []
        jobs = [
            targets.Job("nas", {}, lambda: None),
            targets.Job("github-keys", {}, lambda: None),
            targets.Job("github-keys-remove-extra", {}, lambda: None),
        ]
        published = "b" * 40

        def push(revision):
            events.append(("push", revision))
            return published

        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(deploy, "deployment_plan", return_value=jobs),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(core, "confirm", return_value=True),
            patch.object(repo, "publish", side_effect=push),
            patch.object(deploy, "apply_job",
                         side_effect=lambda name, desired, revision, *_: events.append((name, revision))),
        ):
            self.assertEqual(deploy.deploy(None, self.cache_file, {}), 0)
        self.assertEqual(events, [("github-keys", REVISION), ("push", REVISION), ("nas", published),
                                  ("github-keys-remove-extra", published)])

    def test_actual_remote_revision_recorded_and_other_hosts_still_attempted(self):
        self.enterContext(patch.object(repo, "prepare_publish"))
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "publish", return_value=REVISION),
            patch.object(targets, "live_status", return_value=("pending", "old")),
            patch.object(bc250, "deploy_bc250", return_value="files updated") as bc250_apply,
            patch.object(hosts, "deploy_host",
                         side_effect=(REVISION, "b" * 40, core.DeployError("failed"))),
        ):
            self.assertEqual(deploy.deploy("hosts", self.cache_file, {}, yes=True), 1)
        bc250_apply.assert_called_once()
        saved = storage.load_cache(self.cache_file)
        self.assertEqual(saved["nas"]["inputs"], {"revision": "b" * 40})
        self.assertNotIn("deployed_at", saved["quicksilver"])

    def test_failed_extra_preserves_cache(self):
        def fail():
            raise core.DeployError("upload failed")

        job = targets.Job("recovery", {"keys": "old"}, fail)
        cache = {}
        storage.record(self.cache_file, cache, job, REVISION, "last ISO")
        before = self.cache_file.read_bytes()
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(targets, "extra_job", return_value=job),
        ):
            self.assertEqual(deploy.deploy("recovery", self.cache_file, cache), 1)
        self.assertEqual(self.cache_file.read_bytes(), before)

    def test_public_key_fingerprint_ignores_order_and_comments(self):
        kind = b"ssh-ed25519"
        prefix = len(kind).to_bytes(4, "big") + kind
        keys = [f"ssh-ed25519 {base64.b64encode(prefix + blob).decode()}"
                for blob in (b"example-1", b"example-2")]
        first = json.dumps([key + " original comment" for key in keys])
        second = json.dumps([key + " different comment" for key in reversed(keys)])
        with patch.object(core, "output", side_effect=(first, second)):
            original, changed = ssh_keys.public_keys(), ssh_keys.public_keys()
        self.assertEqual(original, dict.fromkeys(keys, "original comment"))
        self.assertEqual(changed, dict.fromkeys(keys, "different comment"))
        self.assertEqual(ssh_keys.key_fingerprint(original), ssh_keys.key_fingerprint(changed))
        self.assertEqual(ssh_keys.key_fingerprint(original),
                         core.sha256("".join(f"{key}\n" for key in sorted(keys)).encode()))

    def test_shared_inputs_compute_public_and_protected_keys_once(self):
        first = device_key(b"a")

        def output(*args):
            if args[-1] == "main-pub-keys":
                return json.dumps([first])
            if args[-1] == "protected-ssh-keys":
                return "{}"
            raise AssertionError(args)

        with patch.object(core, "output", side_effect=output) as eval_output:
            with core.shared_inputs():
                self.assertEqual(ssh_keys.public_keys(), ssh_keys.public_keys())
                self.assertEqual(ssh_keys.protected_keys("bc250-keys"), {})
                self.assertEqual(ssh_keys.protected_keys("keenetic-keys"), {})
        self.assertEqual([call.args[-1] for call in eval_output.call_args_list],
                         ["main-pub-keys", "protected-ssh-keys"])
        # Outside a shared run, derivations are recomputed on every call.
        with patch.object(core, "output", side_effect=output) as eval_output:
            ssh_keys.public_keys()
            self.assertEqual(eval_output.call_count, 1)

    def test_bc250_live_check_reuses_bundle_built_for_desired(self):
        bundle = ("receiver", {"system": "{}", "home": "{}"})
        with (
            patch.object(bc250, "_build_bc250_bundle", return_value=bundle) as build,
            patch.object(bc250, "bc250_checks", return_value={
                "system": {"drift": [], "inactive": [], "packages": []},
                "home": {"drift": [], "inactive": [], "packages": []},
            }) as checks,
        ):
            with core.shared_inputs():
                job = targets.target_job(cfg.BC250_JOB, REVISION)
                self.assertEqual(targets.live_status(job, {}), ("deployed", "managed files match"))
        build.assert_called_once_with()
        checks.assert_called_once_with(*bundle)

    def test_kindle_live_check_reuses_keys_and_terminfo_built_for_desired(self):
        keys = {device_key(b"a"): "", device_key(b"b"): ""}
        with (
            patch.object(core, "output", return_value=json.dumps(list(keys))) as eval_output,
            patch.object(kindle, "_foot_terminfo_source", return_value="foot|...") as terminfo,
            patch.object(kindle, "live_authorized_keys", return_value="\n".join(keys) + "\n"),
            patch.object(kindle, "terminfo_matches", return_value=True),
            patch.object(kindle, "rss_matches", return_value=True),
        ):
            with core.shared_inputs():
                job = targets.target_job("kindle", REVISION)
                self.assertEqual(targets.live_status(job, {}), ("deployed", ""))
        eval_output.assert_called_once()
        terminfo.assert_called_once_with()

    def test_cached_status_skips_desired_derivation_for_unrecorded_targets(self):
        with (
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "target_job") as target_job,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, names=("nas",)), 0)
        target_job.assert_not_called()
        self.assertIn("unrecorded", stdout.getvalue())

    def test_github_key_job_uses_dedicated_keys_and_only_adds_missing_registrations(self):
        first, second = "ssh-ed25519 Zmlyc3Q=", "ssh-ed25519 c2Vjb25k"
        keys = {first: "configured workstation", second: ""}
        unrelated = {"key": device_key(b"u"), "id": 418, "title": "retired laptop"}
        auth, signing = "/user/keys", "/user/ssh_signing_keys"
        registrations = {
            auth: [[unrelated], [{"key": f"{first} an existing comment"}]],
            signing: [[{"key": second}]],
        }
        added = []
        directory = self.home / "github-auth"
        events = []

        def check_isolation(cwd, env):
            self.assertEqual(cwd, directory)
            self.assertEqual(env["GH_TEMP_CONFIG_DIR"], str(directory))
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertTrue(all(name not in env for name in github.GITHUB_SESSION_UNSET))
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

        def login(*args, cwd, env):
            check_isolation(cwd, env)
            self.assertIn("present         missing  SHA256:p5N7ZLjKpY8Dchu2us9ceMsjX+vg5wsbhM2ZVBRhoI4",
                          stdout.getvalue())
            self.assertIn("missing         present  SHA256:FjZ6rLZ6SgF8jairlWgsyzkIY3gPcRTdoKDgxVZEx8Q",
                          stdout.getvalue())
            self.assertEqual(args[:3], ("gh-temp", "auth", "login"))
            self.assertIn("--skip-ssh-key", args)
            self.assertNotIn("--insecure-storage", args)
            self.assertEqual(args[-2:], ("--scopes", "admin:public_key,admin:ssh_signing_key"))
            (directory / "hosts.yml").write_text("temporary credential")
            events.append("login")

        def gh(*args, cwd, env, **kwargs):
            check_isolation(cwd, env)
            if args == ("gh-temp", "auth", "logout", "--help"):
                return SimpleNamespace(stdout="--no-revoke")
            if args == ("gh-temp", "auth", "logout", "--hostname", "github.com"):
                self.assertTrue((directory / "hosts.yml").exists())
                events.append("revoke")
                return SimpleNamespace(stderr="Revoked GitHub CLI OAuth token for ilma4")
            self.assertEqual(args[:4], ("gh-temp", "api", "--hostname", "github.com"))
            endpoint, *flags = args[4:]
            if endpoint == "/user":
                self.assertEqual(flags, ["--jq", ".login"])
                response = "ilma4\n"
            elif flags == ["--paginate", "--slurp"]:
                response = json.dumps(registrations[endpoint])
            else:
                self.assertEqual(flags[:3], ["--method", "POST", "--silent"])
                self.assertEqual(flags[3:6:2], ["--raw-field", "--raw-field"])
                self.assertTrue(flags[4].startswith("title=nixos-config "))
                key = flags[-1].removeprefix("key=")
                added.append((endpoint, key))
                registrations[endpoint][0].append({"key": key})
                response = ""
            return SimpleNamespace(stdout=response)

        with (
            patch.object(ssh_keys, "public_keys", return_value=keys) as public_keys,
            patch.object(github, "github_public_key_pages", side_effect=registrations.__getitem__),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.dict(os.environ, {"GH_CONFIG_DIR": "/normal", "GH_TOKEN": "normal-token"}),
            patch.object(core, "run", side_effect=login),
            patch.object(core, "probe", side_effect=gh),
            patch.object(shutil, "which", return_value="/bin/gh-temp"),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(repo, "publish") as publish,
            patch.object(core, "confirm", return_value=False) as confirm,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            job = targets.target_job("github-keys", REVISION)
            self.assertEqual(job.desired["destination"], "ilma4@github.com")
            self.assertEqual(targets.live_status(job, {}), (
                "pending", "missing registrations: 1 authentication, 1 signing"
            ))
            cache = {}
            self.assertIn("github-keys", cfg.KEY_JOBS)
            self.assertEqual(deploy.deploy("github-keys", self.cache_file, cache), 0)
            with patch.object(shutil, "which", side_effect=AssertionError("gh not needed")):
                self.assertEqual(deploy.deploy("github-keys", self.cache_file, cache), 0)
            self.assertEqual(targets.live_status(job, {}), ("deployed", ""))
            cleanup = targets.target_job("github-keys-remove-extra", REVISION)
            self.assertEqual(targets.live_status(cleanup, {}), (
                "pending", "1 extra registration(s) available for review"
            ))
            self.assertIn("extra           -", stdout.getvalue())
            self.assertIn(f"present         missing  {ssh_keys.key_label(first)}  'configured workstation'",
                          stdout.getvalue())
            self.assertIn("'retired laptop'", stdout.getvalue())
            self.assertIn("All configured keys are registered; no GitHub login needed.", stdout.getvalue())
            self.assertEqual(os.environ["GH_TOKEN"], "normal-token")
            self.assertEqual(os.environ["GH_CONFIG_DIR"], "/normal")
        publish.assert_not_called()
        confirm.assert_not_called()
        self.assertEqual(events, ["login", "revoke"])
        self.assertFalse(directory.exists())
        self.assertEqual(added, [(auth, second), (signing, first)])
        self.assertIn(unrelated, registrations[auth][0])
        self.assertEqual(cache["github-keys"]["inputs"], job.desired)
        self.assertTrue(all(call.args == ("github-pub-keys",) for call in public_keys.call_args_list))

    def test_github_key_upload_rejects_wrong_account(self):
        api = Mock(return_value="another-user\n")
        with self.assertRaisesRegex(core.DeployError, "expected 'ilma4'"):
            github.upload_github_keys({"ssh-ed25519 first": ""}, api)
        api.assert_called_once_with("/user", "--jq", ".login")

    def test_github_key_upload_checks_both_lists_before_writing(self):
        api = Mock(side_effect=(
            "ilma4\n", "[[]]", core.DeployError("signing key permissions missing")
        ))
        with self.assertRaisesRegex(core.DeployError, "signing key permissions missing"):
            github.upload_github_keys({"ssh-ed25519 first": ""}, api)
        self.assertEqual(len(api.call_args_list), 3)
        self.assertEqual(api.call_args.args, ("/user/ssh_signing_keys", "--paginate", "--slurp"))

    def test_github_removes_only_the_approved_registration_with_unchanged_id(self):
        desired = device_key(b"d")
        extra = device_key(b"e")
        api = Mock(side_effect=(
            "ilma4\n", json.dumps([[{"key": desired}, {"key": extra, "id": 7}]]),
            json.dumps([[{"key": desired}, {"key": extra, "id": 8}]]), ""
        ))
        result = github.remove_github_keys(
            {desired: ""}, api, [("authentication", extra, 5), ("signing", extra, 8)],
        )
        self.assertEqual(len(api.call_args_list), 4)
        api.assert_called_with("/user/ssh_signing_keys/8", "--method", "DELETE", "--silent")
        self.assertIn("removed 1, kept 1 extra", result)

    def test_github_cleanup_refuses_to_delete_when_configured_registrations_are_missing(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        api = Mock(side_effect=("ilma4\n", json.dumps([[{"key": extra, "id": 7}]]), "[[]]"))
        with self.assertRaisesRegex(core.DeployError, "Could not verify the configured GitHub keys"):
            github.remove_github_keys({desired: ""}, api, [("authentication", extra, 7)])
        self.assertEqual(api.call_count, 3)

    def test_github_extra_only_prompts_individually_before_one_time_login(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        directory = self.home / "github-auth"
        def login(*args, **kwargs):
            self.assertEqual(confirm.call_count, 2)
            (directory / "hosts.yml").write_text("temporary credential")

        with (
            patch.object(github, "github_registered_keys", return_value={
                "authentication": {desired: github.GitHubKey(1), extra: github.GitHubKey(7)},
                "signing": {desired: github.GitHubKey(2), extra: github.GitHubKey(8)},
            }),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(shutil, "which", return_value="/bin/gh-temp"),
            patch.object(core, "confirm", side_effect=(False, True)) as confirm,
            patch.object(core, "run", side_effect=login),
            patch.object(github, "remove_github_keys") as remove,
            patch.object(core, "probe", side_effect=(
                SimpleNamespace(stdout="--no-revoke"),
                SimpleNamespace(stderr="Revoked GitHub CLI OAuth token"),
            )),
        ):
            github.deploy_github_keys({desired: ""}, remove_extra=True)
        self.assertIn("authentication", confirm.call_args_list[0].args[0])
        self.assertIn("signing", confirm.call_args_list[1].args[0])
        self.assertEqual(remove.call_args.args[2], [("signing", extra, 8)])

    def test_github_temporary_credentials_are_revoked_if_upload_fails_or_is_interrupted(self):
        directory = self.home / "github-auth"

        def login(*_args, **_kwargs):
            (directory / "hosts.yml").write_text("temporary credential")

        for error in (core.DeployError("upload failed"), KeyboardInterrupt()):
            with (
                self.subTest(error=type(error)),
                patch.object(github, "github_public_key_pages", return_value=[[]]),
                patch.object(storage, "cache_file", return_value=self.cache_file),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(shutil, "which", return_value="/bin/gh-temp"),
                patch.object(core, "run", side_effect=login),
                patch.object(github, "upload_github_keys", side_effect=error),
                patch.object(core, "probe", side_effect=(
                    SimpleNamespace(stdout="--no-revoke"),
                    SimpleNamespace(stderr="Revoked GitHub CLI OAuth token"),
                )) as probe,
            ):
                with self.assertRaises(type(error)):
                    github.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
                self.assertEqual(probe.call_args.args, ("gh-temp", "auth", "logout", "--hostname", "github.com"))
                self.assertFalse(directory.exists())

    def test_github_failed_revocation_keeps_isolated_credentials_for_retry(self):
        directory = self.home / "github-auth"

        def login(*_args, **_kwargs):
            (directory / "hosts.yml").write_text("temporary credential")

        with (
            patch.object(github, "github_public_key_pages", return_value=[[]]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(shutil, "which", return_value="/bin/gh-temp"),
            patch.object(core, "run", side_effect=login) as run,
            patch.object(github, "upload_github_keys"),
            patch.object(core, "probe", side_effect=(
                SimpleNamespace(stdout="--no-revoke"), core.DeployError("network error")
            )),
        ):
            for _ in range(2):
                with self.assertRaisesRegex(core.DeployError, "gh-temp auth logout --hostname github.com"):
                    github.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
            run.assert_called_once()
            self.assertTrue((directory / "hosts.yml").exists())

    def test_github_never_falls_back_to_stock_gh(self):
        with (
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(shutil, "which", side_effect={"gh": "/bin/gh"}.get) as which,
            patch.object(core, "run") as run,
        ):
            with self.assertRaisesRegex(core.DeployError, "gh-temp is required"):
                github.deploy_github_keys({}, review={"complete": False})
        which.assert_called_once_with("gh-temp")
        run.assert_not_called()
        self.assertFalse((self.home / "github-auth").exists())

    def test_github_does_not_log_in_with_a_cli_that_only_removes_local_credentials(self):
        with (
            patch.object(github, "github_public_key_pages", return_value=[[]]),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(shutil, "which", return_value="/bin/gh-temp"),
            patch.object(core, "probe", return_value=SimpleNamespace(stdout="Logout locally")),
            patch.object(core, "run") as run,
        ):
            with self.assertRaisesRegex(core.DeployError, "Upgrade gh"):
                github.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
        run.assert_not_called()
        self.assertFalse((self.home / "github-auth").exists())

    def test_github_does_not_log_in_when_public_status_is_unavailable(self):
        with (
            patch.object(github, "github_public_key_pages", side_effect=OSError("check failed")),
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(core, "run") as run,
            patch.object(core, "probe") as probe,
        ):
            with self.assertRaisesRegex(OSError, "check failed"):
                github.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
        run.assert_not_called()
        probe.assert_not_called()
        self.assertFalse((self.home / "github-auth").exists())

    def test_tailscale_status_tracks_config_but_not_state(self):
        project = self.home / "infra" / "tailscale"
        project.mkdir(parents=True)
        state = project / "terraform.tfstate"
        config = project / "policy.hujson"
        config.write_text("{}")
        with patch.object(core, "ROOT", self.home):
            before = tailscale.tailscale_fingerprint()
            state.write_text("changed state")
            self.assertEqual(tailscale.tailscale_fingerprint(), before)
            config.write_text('{"ssh":[]}')
            self.assertNotEqual(tailscale.tailscale_fingerprint(), before)

    def test_preflight_reuses_pending_tailscale_check_without_probing_it(self):
        job = targets.Job("tailscale", {"config": "new"})
        other = targets.Job("bc250-keys", {"keys": "desired"})
        names = (job.name, other.name)
        observation = storage.record_observation(self.cache_file, {}, job, "pending", "Terraform plan has changes")
        cache = storage.load_cache(self.cache_file)
        with (
            patch.object(targets, "target_job", side_effect=lambda name, _: job if name == job.name else other),
            patch.object(targets, "live_status", return_value=("deployed", "")) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.deployment_plan(names, REVISION, self.cache_file, cache, []), [job])
            live.assert_called_once_with(other, {})
            self.assertIn(f"tailscale: pending (cached, {observation['checked_at']})", stdout.getvalue())
            self.assertEqual(storage.load_cache(self.cache_file)[job.name]["observation"], observation)

            self.assertEqual(deploy.deployment_plan(names, REVISION, self.cache_file, cache, [], refresh=True), [])
            self.assertEqual([call.args[0] for call in live.call_args_list], [other, job, other])
            self.assertEqual(storage.load_cache(self.cache_file)[job.name]["observation"]["state"], "deployed")

    def test_preflight_refreshes_missing_expired_or_invalid_tailscale_checks(self):
        name = "tailscale"
        job = targets.Job(name, {"config": "current"})
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        expired = (now - timedelta(days=30)).isoformat()
        future = (now + timedelta(seconds=1)).isoformat()
        for checked_at, state, inputs in (
            (None, "deployed", job.desired),
            (expired, "deployed", job.desired),
            (future, "deployed", job.desired),
            ("invalid", "deployed", job.desired),
            (now.replace(tzinfo=None).isoformat(), "deployed", job.desired),
            (now.isoformat(), "unknown", job.desired),
            (now.isoformat(), "deployed", {"config": "old"}),
        ):
            with (
                self.subTest(checked_at=checked_at, state=state, inputs=inputs),
                patch.object(storage, "datetime", wraps=datetime) as clock,
                patch.object(targets, "target_job", return_value=job),
                patch.object(targets, "live_status", return_value=("deployed", "")) as live,
            ):
                clock.now.return_value = now
                self.cache_file.unlink(missing_ok=True)
                cache = {}
                if checked_at is not None:
                    check = dict(checked_at=checked_at, state=state, inputs=inputs, detail="")
                    storage.save_entry(self.cache_file, cache, name, {"observation": check})
                self.assertEqual(deploy.deployment_plan((name,), REVISION, self.cache_file, cache, []), [])
                live.assert_called_once()
                saved = storage.load_cache(self.cache_file)[name]["observation"]
                self.assertEqual((saved["checked_at"], saved["inputs"], saved["state"]),
                                 (now.isoformat(), job.desired, "deployed"))

    def test_fresh_tailscale_apply_is_reused_but_status_refresh_still_checks(self):
        job = targets.Job("tailscale", {"config": "current"})
        cache = {}
        applied_at = (datetime.now(timezone.utc) - timedelta(days=29)).isoformat()
        with patch.object(storage, "timestamp", return_value=applied_at):
            storage.record(self.cache_file, cache, job, REVISION)
        with (
            patch.object(cfg, "HOSTS", ()),
            patch.object(cfg, "EXTRAS", (job.name,)),
            patch.object(targets, "target_job", return_value=job),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "live_status", return_value=("deployed", "")) as live,
        ):
            self.assertEqual(deploy.deployment_plan((job.name,), REVISION, self.cache_file, cache, []), [])
            self.assertEqual(deploy.show_status(self.cache_file, cache), 0)
            live.assert_not_called()
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 0)
            live.assert_called_once()

    def test_refresh_persists_live_results_without_rewriting_deployment_history(self):
        name = "bc250-keys"
        job = targets.Job(name, {"keys": "desired"}, lambda: self.fail("status tried to deploy"))
        cache = {}
        storage.record(self.cache_file, cache, job, REVISION)
        deployment = cache[name].copy()
        with (
            patch.object(cfg, "HOSTS", ()),
            patch.object(cfg, "EXTRAS", (name,)),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "extra_job", return_value=job),
            patch.object(targets, "live_status", return_value=("pending", "1 main key missing")) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 0)
            saved = storage.load_cache(self.cache_file)
            self.assertEqual(cache, saved)
            self.assertEqual(deploy.multiplex.call_args.args[1], {name: []})
            self.assertIn("1 main key missing", stdout.getvalue().split("Live status summary:")[1])
            stdout.seek(0)
            stdout.truncate()
            self.assertEqual(deploy.show_status(self.cache_file, saved), 0)
            deploy.multiplex.assert_called_once()
        live.assert_called_once()
        self.assertIn("pending", stdout.getvalue())
        self.assertIn("1 main key missing", stdout.getvalue())
        observation = saved[name].pop("observation")
        self.assertEqual(saved[name], deployment)
        self.assertEqual(observation["state"], "pending")
        self.assertRegex(observation["checked_at"], r"^\d{4}-\d{2}-\d{2}T.*\+00:00$")
        self.assertEqual(storage.offer_reason(job, cache[name]), "1 main key missing")

    def test_refresh_reports_key_details_in_job_output_not_the_summary_or_cache(self):
        first, second, third, fourth = (device_key(byte) for byte in (b"a", b"b", b"c", b"d"))
        keys = {first: "workstation", second: "laptop", third: "new key"}
        pages = {
            "/user/keys": [[{"key": first, "id": 1, "title": "registered workstation"},
                            {"key": fourth, "id": 4, "title": "retired key"}]],
            "/user/ssh_signing_keys": [[{"key": key} for key in keys]],
        }
        options = 'from="192.0.2.0/24"'
        with (
            patch.object(cfg, "HOSTS", ()),
            patch.object(cfg, "EXTRAS", ("bc250-keys", "bc250-keys-remove-extra", "hetzner-keys",
                                           cfg.GITHUB_KEY_JOB, "github-keys-remove-extra")),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(ssh_keys, "public_keys", return_value=keys),
            patch.object(ssh_keys, "protected_keys", return_value={}),
            patch.object(ssh_keys, "live_authorized_keys", side_effect=lambda name: (
                f"{first} remote comment\n{options} {second}\n{fourth} old key\ninvalid line\n"
                if name == "bc250-keys" else "\n".join(keys)
            )) as authorized,
            patch.object(github, "github_public_key_pages", side_effect=pages.__getitem__) as registered,
            patch.object(core, "confirm") as confirm,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, refresh=True), 0)
        logs, summary = stdout.getvalue().split("Live status summary:")
        self.assertIn(f"present: {ssh_keys.key_label(first)}  'remote comment'", logs)
        self.assertIn(f"missing unrestricted entry: {ssh_keys.key_label(second)}  'laptop'", logs)
        self.assertIn(f"restricted: {ssh_keys.key_label(second)}  'laptop'  (options: {options!r})", logs)
        self.assertIn(f"missing: {ssh_keys.key_label(third)}  'new key'", logs)
        self.assertIn(f"extra: {ssh_keys.key_label(fourth)}  'old key'", logs)
        self.assertIn("1 line(s) not parsed as OpenSSH keys", logs)
        self.assertNotIn(f"SSH keys on {cfg.HETZNER}:", logs)
        self.assertIn("Authentication  Signing  Key", logs)
        self.assertIn(f"missing         present  {ssh_keys.key_label(second)}  'laptop'", logs)
        self.assertIn(f"extra           -        {ssh_keys.key_label(fourth)}  'retired key'", logs)
        self.assertIn("'registered workstation'", logs)
        self.assertRegex(summary, r"bc250:\n  keys .*2 main key\(s\) missing\n"
                                  r"  keys-remove-extra .*1 extra key\(s\) available for review")
        self.assertRegex(summary, r"github:\n  keys .*missing registrations: 2 authentication\n"
                                  r"  keys-remove-extra .*1 extra registration\(s\) available for review")
        self.assertNotIn("SHA256:", summary)
        self.assertNotIn("SHA256:", self.cache_file.read_text())
        self.assertEqual([call.args[0] for call in authorized.call_args_list], ["bc250-keys", "hetzner-keys"])
        self.assertEqual([call.args[0] for call in registered.call_args_list], list(pages))
        confirm.assert_not_called()

    def test_paired_key_checks_share_failures_only_within_one_refresh(self):
        add = "bc250-keys"
        cleanup = "bc250-keys-remove-extra"
        with (
            patch.object(ssh_keys, "public_keys", return_value={device_key(b"a"): ""}),
            patch.object(ssh_keys, "protected_keys", return_value={}),
            patch.object(ssh_keys, "live_authorized_keys", side_effect=[
                core.TargetUnavailable("Connection refused"), "", core.DeployError("invalid response"),
            ]) as probe,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            for names, state, detail in (
                ((cleanup, add), "unavailable", "Connection refused"),
                ((cleanup,), "deployed", ""),
                ((add, cleanup), "unknown", "invalid response"),
            ):
                checks = deploy.check_targets(names, REVISION, self.cache_file, {})
                self.assertEqual({name: (check["state"], check["detail"]) for name, check in checks.items()},
                                 dict.fromkeys(names, (state, detail)))
        self.assertEqual(probe.call_count, 3)

    def test_refresh_workers_share_key_evaluations_but_plan_rechecks_inputs(self):
        names = ("bc250-keys", "bc250-keys-remove-extra", "hetzner-keys",
                 cfg.GITHUB_KEY_JOB, "github-keys-remove-extra")
        first, changed = device_key(b"a"), device_key(b"b")
        values = {"main-pub-keys": [first], "protected-ssh-keys": {}, "github-pub-keys": [first]}
        cache = {}

        def eval_keys(*args):
            return json.dumps(values[args[-1]])

        def live_status(job, entry, **kwargs):
            # Simulate an edit after the refresh's first worker read the keys.
            values["main-pub-keys"] = [changed]
            return "pending", "keys differ"

        with (
            patch.object(core, "output", side_effect=eval_keys) as evaluate,
            patch.object(core, "probe", side_effect=lambda *args: SimpleNamespace(stdout=json.dumps(values))) as batch,
            patch.object(targets, "live_status", side_effect=live_status),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            jobs = deploy.deployment_plan(names, REVISION, self.cache_file, cache, [])
            self.assertEqual([job.name for job in jobs], list(names[-2:]))
            self.assertEqual(stdout.getvalue().count("Inputs changed after the live check"), 3)
            batch.assert_called_once_with("nix", "eval", "--json", "--file", "constants.nix",
                                          "--apply", ssh_keys.KEY_SETTINGS)
            self.assertEqual(sorted(call.args[-1] for call in evaluate.call_args_list),
                             sorted(values))

            evaluate.reset_mock()
            batch.reset_mock()
            checks = deploy.check_targets(names, REVISION, self.cache_file, cache)
            self.assertEqual(checks[names[0]]["inputs"]["keys"], ssh_keys.key_fingerprint([changed]))
            batch.assert_called_once()
            evaluate.assert_not_called()

    def test_failed_key_batch_falls_back_to_independent_evaluations(self):
        names = (cfg.GITHUB_KEY_JOB, "bc250-keys")

        def eval_key(*args):
            if args[-1] == "github-pub-keys":
                raise core.DeployError("broken GitHub key configuration")
            return json.dumps({"main-pub-keys": [device_key(b"a")], "protected-ssh-keys": {}}[args[-1]])

        with (
            patch.object(core, "probe", side_effect=core.DeployError("batch evaluation failed")) as batch,
            patch.object(core, "output", side_effect=eval_key),
            patch.object(targets, "live_status", return_value=("deployed", "")),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            checks = deploy.check_targets(names, REVISION, self.cache_file, {})
            batch.assert_called_once()
        self.assertEqual(checks[names[0]]["state"], "unknown")
        self.assertEqual(checks[names[0]]["detail"], "broken GitHub key configuration")
        self.assertEqual(checks[names[1]]["state"], "deployed")

    def test_inventory_runs_read_only_and_is_listed_in_status_and_deploy_results(self):
        name = f"{cfg.LOCAL}-zed"
        data_home = self.home / ".local/share"
        zed_root = self.home / "Library/Application Support/Zed" if sys.platform == "darwin" else data_home / "zed"
        extension = zed_root / "extensions/installed/extra-extension"
        extension.mkdir(parents=True)
        (extension / "extension.toml").touch()
        settings = {"home": str(self.home), "dataHome": str(data_home), "extensions": []}
        with (
            patch.dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(data_home)),
            patch.object(inventory, "audit_targets", return_value=(name,)),
            patch.object(inventory, "local_output", return_value="msi-modern"),
            patch.object(cfg, "HOSTS", ()),
            patch.object(cfg, "EXTRAS", ()),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(inventory, "audit_settings", return_value=settings),
            patch.object(core, "confirm") as confirm,
            patch.object(repo, "prepare_publish") as publish,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, refresh=True, audit="zed"), 0)
            self.assertIn("Extensions: extra-extension", stdout.getvalue().split("Live status summary:")[1])
            self.assertEqual(deploy.deploy("deploy", self.cache_file, {}), 0)
            self.assertIn("Extensions: extra-extension", stdout.getvalue().split("Deployment summary:")[1])
        confirm.assert_not_called()
        publish.assert_not_called()
        self.assertNotIn("deployed_at", storage.load_cache(self.cache_file)[name])

    def test_inventory_does_not_connect_to_disabled_profiles(self):
        with patch.object(inventory, "audit_settings", return_value=None), patch.object(inventory, "audit_probe") as probe:
            self.assertEqual(inventory.live_audit("nas-zed", REVISION), ("reported", "zed is not enabled for ilma4"))
        probe.assert_not_called()

    def test_refresh_batches_audit_evaluations_per_host_only_for_selected_pairs(self):
        names = ("nas-zed", "nas-pi", "quicksilver-zed")
        settings = {"home": str(self.home)}
        with (
            patch.object(inventory, "evaluate_settings", side_effect=({"zed": None, "pi": settings}, None)) as evaluate,
            patch.object(inventory, "audit_probe", return_value=json.dumps([str(self.home), {}])) as probe,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            checks = deploy.check_targets(names, REVISION, self.cache_file, {})
        self.assertEqual(list(checks), list(names))
        self.assertEqual([check["state"] for check in checks.values()], ["reported"] * 3)
        first, second = evaluate.call_args_list
        self.assertEqual(first.args[:3], ("nas", "ilma4", REVISION))
        for app, expression in inventory.AUDIT_SETTINGS.items():
            self.assertIn(f"{app} = ({expression}) usr;", first.args[3])
        self.assertEqual(second.args, ("quicksilver", "malakhov", REVISION, inventory.AUDIT_SETTINGS["zed"]))
        probe.assert_called_once_with("nas", "ilma4", str(self.home), "pi", settings)

    def test_failed_audit_batch_falls_back_to_independent_evaluations(self):
        with (
            patch.object(inventory, "evaluate_settings", side_effect=(
                core.DeployError("batch failed"), core.DeployError("broken Zed settings"), None,
            )) as evaluate,
            patch.object(inventory, "audit_probe") as probe,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            checks = deploy.check_targets(("nas-zed", "nas-pi"), REVISION, self.cache_file, {})
        self.assertEqual(checks["nas-zed"]["state"], "unknown")
        self.assertEqual(checks["nas-zed"]["detail"], "broken Zed settings")
        self.assertEqual(checks["nas-pi"]["state"], "reported")
        self.assertEqual(evaluate.call_count, 3)
        self.assertEqual([call.args[-1] for call in evaluate.call_args_list[1:]],
                         [inventory.AUDIT_SETTINGS[app] for app in ("zed", "pi")])
        probe.assert_not_called()

    def test_refresh_can_cache_a_target_without_a_deployment_record(self):
        job = targets.Job("hetzner-keys", {"keys": "desired"}, lambda: None)
        cache = {}
        storage.record_observation(self.cache_file, cache, job, "deployed", "")
        saved = storage.load_cache(self.cache_file)[job.name]
        self.assertNotIn("deployed_at", saved)
        self.assertIsNone(storage.offer_reason(job, saved))
        changed = targets.Job(job.name, {"keys": "changed"}, job.deploy)
        self.assertIsNone(storage.matching_observation(changed, saved))
        self.assertEqual(storage.offer_reason(changed, saved), "unrecorded")
        storage.record(self.cache_file, cache, changed, REVISION)
        self.assertNotIn("observation", storage.load_cache(self.cache_file)[job.name])

    def test_refresh_caches_unclassified_probe_error_as_unknown(self):
        name = "bc250-keys"
        job = targets.Job(name, {"keys": "desired"}, lambda: None)
        cache = {}
        storage.record_observation(self.cache_file, cache, job, "deployed", "")
        with (
            patch.object(cfg, "HOSTS", ()),
            patch.object(cfg, "EXTRAS", (name,)),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "extra_job", return_value=job),
            patch.object(targets, "live_status", side_effect=core.DeployError("invalid response")),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 1)
        self.assertEqual(storage.load_cache(self.cache_file)[name]["observation"]["state"], "unknown")

    def test_cached_and_live_summaries_share_colors(self):
        names = ("nas", "bc250", "quicksilver", "recovery")
        cache = {}
        with (
            patch.object(cfg, "HOSTS", names),
            patch.object(cfg, "EXTRAS", ()),
            patch.object(repo, "working_copy", return_value=(REVISION, False)),
            patch.object(targets, "target_job", side_effect=lambda name, rev: targets.Job(name, {}, lambda: None)),
            patch.object(targets, "live_status", side_effect=[
                ("deployed", "up to date"), ("pending", "files differ"),
                core.TargetUnavailable("Connection refused"), core.DeployError("invalid response"),
            ]) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
            patch.object(stdout, "isatty", return_value=True) as tty,
            patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": ""}),
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 1)
            rows = stdout.getvalue().split("Live status summary:\n", 1)[1]
            self.assertRegex(rows, r"bc250:\n  config +[^\n]*\n  recovery +[^\n]*\nquicksilver\.config ")
            for code, state in (("32", "deployed"), ("33", "pending"), ("38;5;208", "unavailable"), ("31", "unknown")):
                self.assertIn(f"\x1b[{code}m{state}", rows)
            saved = storage.load_cache(self.cache_file)
            self.assertEqual(saved["quicksilver"]["observation"]["state"], "unavailable")
            for use_tty, no_color in [(True, ""), (True, "1"), (False, "")]:
                with self.subTest(use_tty=use_tty, no_color=no_color), patch.dict(os.environ, NO_COLOR=no_color):
                    tty.return_value = use_tty
                    stdout.seek(0)
                    stdout.truncate()
                    self.assertEqual(deploy.show_status(self.cache_file, saved), 1)
                    cached_rows = stdout.getvalue().split("\n", 1)[1]
                    if use_tty and not no_color:
                        self.assertEqual(cached_rows, rows)
                    else:
                        self.assertNotIn("\x1b", cached_rows)
        self.assertEqual(live.call_count, len(names))

    def test_ssh_transport_errors_are_distinct_from_failed_remote_commands(self):
        for args, code, stderr, expected in (
            (("ssh", "test"), 255, "ssh: connect to host test port 22: Connection refused", core.TargetUnavailable),
            (("sftp", "test"), 1, "ssh: Could not resolve hostname test\nConnection closed", core.TargetUnavailable),
            (("ssh", "test"), 1, "build failed: Connection refused", core.DeployError),
            (("terraform", "plan"), 255, "Connection refused", core.DeployError),
        ):
            with self.subTest(args=args, code=code), patch.object(
                subprocess, "run", return_value=SimpleNamespace(returncode=code, stderr=stderr)
            ):
                with self.assertRaises(expected) as ctx:
                    core.probe(*args)
                self.assertIs(type(ctx.exception), expected)

    def test_quicksilver_relays_login_url_before_waiting_for_sign_in(self):
        approval = self.home / "approved"
        url = "https://login.tailscale.com/a/test"
        spawn = subprocess.Popen
        program = """
import sys, time
from pathlib import Path
print('# Tailscale SSH requires an additional check.', file=sys.stderr, flush=True)
print('# To authenticate, visit: ' + sys.argv[1], file=sys.stderr, flush=True)
for _ in range(150):
    if Path(sys.argv[2]).exists():
        print(sys.argv[3])
        break
    time.sleep(.02)
else:
    sys.exit(1)
"""
        output = io.StringIO()

        def display(text):
            output.write(text)
            if url in output.getvalue():
                approval.touch()

        def fake_ssh(command, **kwargs):
            self.assertEqual(command[:3], ("tailscale", "ssh", "malakhov@quicksilver"))
            return spawn((sys.executable, "-c", program, url, str(approval), REVISION), **kwargs)

        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys, "stderr", Mock(write=display)),
            patch.object(subprocess, "Popen", side_effect=fake_ssh),
        ):
            self.assertEqual(hosts.quicksilver_revision(), REVISION)
        self.assertEqual(output.getvalue().count(url), 1)

    def test_noninteractive_quicksilver_auth_returns_unavailable_without_printing_url(self):
        spawn = subprocess.Popen
        url = "https://login.tailscale.com/a/test"
        program = f"import sys, time; print({('To authenticate, visit: ' + url)!r}, file=sys.stderr); time.sleep(5)"
        with (
            patch.object(sys.stdin, "isatty", return_value=False),
            patch.object(sys, "stderr", new_callable=io.StringIO) as stderr,
            patch.object(subprocess, "Popen", side_effect=lambda command, **kwargs:
                         spawn((sys.executable, "-u", "-c", program), **kwargs)),
        ):
            with self.assertRaisesRegex(core.TargetUnavailable, "Tailscale SSH login required") as error:
                hosts.quicksilver_revision()
        self.assertNotIn(url, str(error.exception))
        self.assertEqual(stderr.getvalue(), "")

    def test_deploy_worker_reports_unavailable_ssh(self):
        deps = {"nas": []}
        with patch.object(deploy, "apply_job", side_effect=subprocess.CalledProcessError(255, ("ssh", "nas"))):
            states = deploy.run_workers(self.home / "plan.json", self.cache_file, REVISION, deps, [],
                                        operation="deploy", specs={"nas": [{}, None]})
        self.assertEqual(states, {"nas": "unavailable"})

    def test_live_keys_does_not_count_commented_or_restricted_keys(self):
        job = targets.Job("bc250-keys", {"destination": cfg.BC250}, lambda: None)
        first, second = device_key(b"a"), device_key(b"b")
        with (
            patch.object(ssh_keys, "public_keys", return_value={first: "", second: ""}),
            patch.object(ssh_keys, "live_authorized_keys", return_value=(
                f"# {second}\n" f'from="192.0.2.0/24" {second}\n'
                f"{first} some comment\n"
            )),
        ):
            self.assertEqual(targets.live_status(job, None), ("pending", "1 main key(s) missing"))

    def test_device_report_shows_comments_for_missing_and_existing_keys(self):
        first, second, third = (device_key(byte) for byte in (b"a", b"b", b"c"))
        with (
            patch.object(ssh_keys, "live_authorized_keys", return_value=f"{second}\n{third} remote comment\n"),
            patch.object(core, "run") as run,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            ssh_keys.deploy_keys("bc250-keys", "bc250", None, {
                first: "missing workstation key", second: "configured comment", third: "another comment",
            }, protected={})
        self.assertIn(f"missing: {ssh_keys.key_label(first)}  'missing workstation key'", stdout.getvalue())
        self.assertIn(f"present: {ssh_keys.key_label(second)}  'configured comment'", stdout.getvalue())
        self.assertIn(f"present: {ssh_keys.key_label(third)}  'remote comment'", stdout.getvalue())
        self.assertEqual(run.call_args.kwargs["input"], f"{first}\n")

    def test_keenetic_uses_verified_endpoint_for_install_and_refresh(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(ssh_keys, "public_keys", return_value={device_key(b"a"): ""}),
            patch.object(ssh_keys, "protected_keys", return_value={}),
            patch.object(core, "run") as run,
            patch.object(core, "probe", return_value=SimpleNamespace(stdout=b"")) as probe,
        ):
            job = targets.extra_job("keenetic-keys", REVISION)
            job.deploy()
            ssh_keys.live_authorized_keys("keenetic-keys")
        endpoint = ("-p", "2222", "--", "admin@192.168.1.1")
        self.assertEqual(job.desired["destination"], "admin@192.168.1.1:2222")
        self.assertEqual(run.call_args.args[-5:-1], endpoint)
        self.assertEqual(probe.call_args.args[-5:-1], endpoint)

    def test_device_removal_without_sha256sum_preserves_bytes_and_checks_for_changes(self):
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir()
        authorized_keys = ssh_dir / "authorized_keys"
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        for tool in ("sh", "mkdir", "rm", "dd", "cat", "wc", "diff", "mv"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        before = "# café\r\nkeep\r\nremove"
        after = "# café\r\nkeep\r\n"
        authorized_keys.write_bytes(before.encode())

        with (
            patch.dict(os.environ, HOME=str(self.home), PATH=str(bin_dir)),
            patch.object(core, "PROBE_SSH", (str(bin_dir / "sh"), "-c")),
            patch.object(ssh_keys, "ssh_target", return_value=()),
        ):
            expected = ssh_keys.live_authorized_keys("keenetic-keys")
            self.assertEqual(expected, before)
            for unchanged in (False, True):
                current = before if unchanged else before + "\n"
                authorized_keys.write_bytes(current.encode())
                if unchanged:
                    ssh_keys.replace_authorized_keys("keenetic-keys", cfg.KEENETIC, "2222", expected, after)
                    self.assertEqual(authorized_keys.read_bytes(), after.encode())
                    self.assertEqual(authorized_keys.stat().st_mode & 0o777, 0o600)
                else:
                    with self.assertRaisesRegex(core.DeployError, "changed since review"):
                        ssh_keys.replace_authorized_keys("keenetic-keys", cfg.KEENETIC, "2222", expected, after)
                    self.assertEqual(authorized_keys.read_bytes(), current.encode())
                self.assertEqual(list(ssh_dir.iterdir()), [authorized_keys])

    def test_device_removal_is_per_entry_and_shows_ssh_options_even_with_yes(self):
        desired, extra, restricted = (device_key(byte) for byte in (b"d", b"e", b"r"))
        with_options = f'command="wrapper \\"arg with spaces\\"",no-pty {restricted} cron backup\n'
        before = f"# keep comment\n{desired}\n{extra} keep this\n{with_options}"
        for name in ("bc250-keys", "keenetic-keys", "hetzner-keys"):
            with (
                self.subTest(name=name),
                patch.object(ssh_keys, "public_keys", return_value={desired: ""}),
                patch.object(ssh_keys, "protected_keys", return_value={}),
                patch.object(ssh_keys, "live_authorized_keys", return_value=before),
                patch.object(repo, "clean_revision", return_value=REVISION),
                patch.object(core, "confirm", side_effect=(False, True)) as confirm,
                patch.object(ssh_keys, "replace_authorized_keys") as replace,
                patch.object(core, "run") as run,
                patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
            ):
                self.assertEqual(deploy.deploy(name + "-remove-extra", self.cache_file, {}, yes=True), 0)
                self.assertEqual(confirm.call_count, 2)
                self.assertIn("options:", confirm.call_args.args[0])
                self.assertIn("arg with spaces", confirm.call_args.args[0])
                self.assertIn("arg with spaces", stdout.getvalue())
                self.assertIn("Deployment summary:", stdout.getvalue())
                self.assertIn("removed 1, kept 1 extra", stdout.getvalue())
                replace.assert_called_once()
                self.assertEqual(replace.call_args.args[-2:], (
                    before, f"# keep comment\n{desired}\n{extra} keep this\n"
                ))
                run.assert_not_called()

    def test_hetzner_removal_does_not_replace_if_file_changed_after_staging(self):
        with (
            patch.object(ssh_keys, "storage_sftp") as sftp,
            patch.object(ssh_keys, "live_authorized_keys", return_value="changed"),
        ):
            with self.assertRaisesRegex(core.DeployError, "changed since review"):
                ssh_keys.replace_authorized_keys("hetzner-keys", cfg.HETZNER, "23", "before", "after")
        self.assertEqual(sftp.call_count, 2)
        self.assertTrue(sftp.call_args_list[0].args[2].startswith("put "))
        self.assertTrue(sftp.call_args_list[1].args[2].startswith("-rm "))

    def test_live_local_requires_matching_active_generation_if_revision_is_null(self):
        job = targets.Job(cfg.LOCAL, {"revision": REVISION}, lambda: None)
        entry = {"generation": "/nix/store/deployed", "inputs": job.desired}
        with patch.object(core, "probe", return_value=SimpleNamespace(stdout="null\n")):
            with patch.object(hosts, "current_generation", return_value="/nix/store/deployed"):
                self.assertEqual(targets.live_status(job, entry)[0], "deployed")
            with patch.object(hosts, "current_generation", return_value="/nix/store/other"):
                self.assertEqual(targets.live_status(job, entry)[0], "pending")

    def test_live_tailscale_plan_exit_two_means_pending(self):
        job = targets.Job("tailscale", {}, lambda: None)
        with (
            patch.object(tailscale, "terraform_command", return_value=("terraform-wrapper", "status")),
            patch.object(core, "probe", return_value=SimpleNamespace(returncode=2)) as probe,
        ):
            self.assertEqual(targets.live_status(job, None), ("pending", "Terraform plan has changes"))
        self.assertEqual(probe.call_args.args, ("terraform-wrapper", "status"))
        self.assertEqual(probe.call_args.kwargs["ok"], (0, 2))

    def test_tailscale_status_reports_wrapped_acl_failure(self):
        stderr = ('Error: Invalid ACL\n\n  with tailscale_acl.policy,\n\n'
                  'ACL validation failed: test(s) failed; quicksilver4 "nas6:22": no matching\n'
                  'IP protocol\n\nunrelated output')
        with (
            patch.object(tailscale, "terraform_command", return_value=("terraform-wrapper", "status")),
            patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr=stderr)),
            self.assertRaises(core.DeployError) as error,
        ):
            tailscale.live_tailscale()
        self.assertIn('quicksilver4 "nas6:22": no matching IP protocol', str(error.exception))
        self.assertNotIn("unrelated", str(error.exception))

    def test_interactive_tailscale_status_keeps_terminal_for_sudo(self):
        job = targets.Job("tailscale", {}, lambda: None)
        for interactive in (True, False):
            with (
                patch.object(sys.stdin, "isatty", return_value=interactive),
                patch.object(tailscale, "terraform_command", return_value=("terraform-wrapper", "status")),
                patch.object(core, "probe", return_value=SimpleNamespace(returncode=0)) as probe,
            ):
                self.assertEqual(targets.live_status(job, None)[0], "deployed")
            self.assertEqual(probe.call_args.kwargs["detached"], not interactive)

    def test_tailscale_uses_tools_on_path_without_invoking_nix(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(shutil, "which", side_effect=lambda tool: f"/bin/{tool}"),
        ):
            for action in ("status", "deploy"):
                self.assertEqual(tailscale.terraform_command(action),
                                 ("./infra/tailscale/terraform.sh", action))

    def test_missing_terraform_tools_suggests_loading_the_shell(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(core.DeployError, "Run nix develop or reload direnv"):
                tailscale.terraform_command("status")

    def test_live_recovery_checks_release_keys_and_boot_files(self):
        first, second = device_key(b"a"), device_key(b"b")
        job = targets.Job("recovery", {"release": "26.11", "keys": ssh_keys.key_fingerprint([first])},
                         lambda: None)
        with (
            patch.object(ssh_keys, "public_keys", return_value={first: "new key"}),
            patch.object(core, "probe", return_value=SimpleNamespace(
                stdout=f"26.05.old\nmismatch\n{second} old key\n"
            )),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(targets.live_status(job, None), (
                "pending", "26.05.old; want 26.11; SSH keys differ; boot entry or files differ"
            ))
            self.assertIn(f"missing: {ssh_keys.key_label(first)}  'new key'", stdout.getvalue())
            self.assertIn(f"extra: {ssh_keys.key_label(second)}  'old key'", stdout.getvalue())
        with (
            patch.object(core, "probe", return_value=SimpleNamespace(stdout=f"26.11.current\nmatch\n{first}\n")),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(targets.live_status(job, None), ("deployed", "26.11.current"))
            self.assertEqual(stdout.getvalue(), "")

    def test_explicit_recovery_records_baseline_without_publishing_hosts(self):
        job = targets.Job("recovery", {"release": "26.11", "keys": "new"}, lambda: "bc250:ISO")
        with (
            patch.object(repo, "clean_revision", return_value=REVISION),
            patch.object(targets, "extra_job", return_value=job),
            patch.object(repo, "publish") as publish,
        ):
            self.assertEqual(deploy.deploy("recovery", self.cache_file, {}), 0)
        publish.assert_not_called()
        entry = storage.load_cache(self.cache_file)["recovery"]
        self.assertEqual(entry["detail"], "bc250:ISO")
        self.assertFalse(storage.offer_reason(job, entry))

    def run_receiver(self, script, *args, data):
        return subprocess.run(("sh", "-c", script, "sh", *args), input=data,
                              env=dict(os.environ, HOME=str(self.home)), capture_output=True)

    def test_linux_key_install_is_additive_and_idempotent(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        file.write_text("ssh-ed25519 old without a newline")
        for _ in range(2):
            # The Keenetic shell does not supply mktemp.
            result = self.run_receiver("mktemp() { exit 99; }\n" + ssh_keys.ADD_KEYS,
                                       data=b"ssh-ed25519 new\n")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(file.read_text(), "ssh-ed25519 old without a newline\nssh-ed25519 new\n")
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_linux_key_install_does_not_override_restrictions(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        previous = 'command="restricted command" ssh-ed25519 limited\n'
        file.write_text(previous)
        result = self.run_receiver(ssh_keys.ADD_KEYS, data=b"ssh-ed25519 new\nssh-ed25519 limited\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(file.read_text(), previous)

    def test_remote_key_replacement_refuses_truncated_input(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        previous = b"original keys\n"
        file.write_bytes(previous)
        receiver = ("stage=.stage\n" f"expected_size={len(previous)}\n" "replacement_size=9\n"
                    + ssh_keys.REPLACE_AUTHORIZED_KEYS)
        result = self.run_receiver(receiver, data=previous + b"approved")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Incomplete authorized_keys replacement", result.stderr)
        self.assertEqual(file.read_bytes(), previous)
        self.assertFalse((file.parent / ".stage").exists())

    def test_recovery_upload_passes_size_checksum_and_raw_iso_to_receiver(self):
        data = b"example ISO data\x00\xff"
        pin = "public host key"
        image = self.home / "recovery.iso"
        image.write_bytes(data)

        receiver = (core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh").read_text()
        header_size = len(recovery.receiver_header(receiver).encode())

        def ssh(*args, input=None, stdin=None):
            self.assertEqual(args[-2], cfg.BC250)
            tokens = shlex.split(args[-1])
            self.assertEqual(tokens[:6],
                             ["sudo", "-n", "unshare", "--mount", "--propagation", "private"])
            self.assertEqual(tokens[6:9], ["/usr/bin/python", "-I", "-c"])
            self.assertEqual(tokens[10], str(header_size))
            # The receiver rides as the first stdin line, never in the
            # command string (Dropbear rejects commands over 9000 bytes).
            self.assertLess(len(args[-1]), 9000)
            if input is not None:
                self.assertEqual(tokens[-2:], ["prepare-recovery-bc250", core.sha256(pin.encode())])
                header, _, rest = input.partition("\n")
                self.assertEqual(json.loads(header), receiver)
                self.assertEqual(rest, "")
                return
            self.assertTrue(args[-1].endswith(f"deploy-recovery-bc250 {core.sha256(data)} {len(data)}"))
            stdin.seek(0)
            header, _, rest = stdin.read().partition(b"\n")
            self.assertEqual(json.loads(header), receiver)
            self.assertEqual(rest, data)

        with (
            patch.object(recovery, "build_iso", return_value=image) as build,
            patch.object(repo, "check_revision"),
            patch.object(core, "output", return_value=pin),
            patch.object(core, "run", side_effect=ssh) as call,
        ):
            result = recovery.deploy_recovery(REVISION)
        self.assertEqual(build.call_args.args[1], REVISION)
        self.assertEqual(call.call_count, 2)
        self.assertIn("/dev/nvme0n1p3", result)

    def test_recovery_command_is_under_dropbear_limit_and_preserves_binary_payload(self):
        payload = b"\x00\xffpayload\nsecond\x00"
        header = (json.dumps('cat; printf "\\n$0 %s" "$1"') + "\n").encode()
        command = recovery.receiver_command("status", len(header))
        tokens = shlex.split(command)
        self.assertLess(len(command), 9000)
        self.assertEqual(tokens[6:9], ["/usr/bin/python", "-I", "-c"])
        result = subprocess.run((sys.executable, "-I", "-c", tokens[9], tokens[10], "mode-test", "arg1"),
                                input=header + payload, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload + b"\nmode-test arg1")
        # Truncated header must fail rather than execute partial script data.
        short = subprocess.run((sys.executable, "-I", "-c", tokens[9], tokens[10], "mode-test"),
                               input=header[:-1], capture_output=True)
        self.assertNotEqual(short.returncode, 0)

    def test_recovery_release_is_cached_by_revision(self):
        flake = f"git+{self.home.as_uri()}?ref=HEAD"
        with (
            patch.object(storage, "cache_file", return_value=self.cache_file),
            patch.object(repo, "flake_ref", return_value=nullcontext(flake)) as flake_ref,
            patch.object(core, "output", return_value="26.11") as output,
        ):
            self.assertEqual(recovery.recovery_release(REVISION), "26.11")
            self.assertEqual(recovery.recovery_release(REVISION), "26.11")
        flake_ref.assert_called_once_with(REVISION)
        output.assert_called_once()
        cached = json.loads(storage.recovery_release_cache_file(self.cache_file).read_text())
        self.assertEqual(cached, {REVISION: "26.11"})

    def test_recovery_does_not_build_or_upload_when_host_key_preflight_fails(self):
        error = subprocess.CalledProcessError(1, ["ssh"])
        with (
            patch.object(recovery, "build_iso") as build,
            patch.object(repo, "check_revision"),
            patch.object(core, "output", return_value="old pin"),
            patch.object(core, "run", side_effect=error) as run,
            self.assertRaisesRegex(core.DeployError, "recovery SSH preflight failed"),
        ):
            recovery.deploy_recovery(REVISION)
        run.assert_called_once()
        build.assert_not_called()

    def test_macos_recovery_build_sends_the_git_flakes_derivation(self):
        flake = f"git+{self.home.as_uri()}?ref=HEAD"
        drv = "/nix/store/example-recovery.iso.drv"
        tmp = "/tmp/i4-recovery.ABC123"
        image = self.home / "recovery.iso"
        image.touch()
        with (
            patch.object(repo, "flake_ref", return_value=nullcontext(flake)) as flake_ref,
            patch.object(platform, "system", return_value="Darwin"),
            patch.object(core, "output", side_effect=(drv, tmp)) as output,
            patch.object(core, "run") as run,
        ):
            self.assertEqual(recovery.build_iso(self.home, REVISION), image)
        flake_ref.assert_called_once_with(REVISION)
        self.assertEqual(output.call_args_list[0].args, (
            "nix", "eval", "--no-update-lock-file", "--raw", f"{flake}#{recovery.ISO_OUTPUT}.drvPath",
        ))
        self.assertEqual(run.call_args_list[0].args, ("nix", "copy", "--to", f"ssh://{recovery.BUILDER}", drv))
        self.assertEqual(shlex.split(run.call_args_list[1].args[-1])[:3], ["nix", "build", f"{drv}^out"])

    def test_recovery_receiver_requires_matching_live_identity(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
set -euo pipefail
source "$1"
key_dir=$2
recovery_identity() { [[ $1 == ro ]] && cat "$key_dir/key.pub"; }
matches_recovery_identity "$2/entry"
"""
        key = self.home / "key"
        subprocess.run(("ssh-keygen", "-qt", "ecdsa", "-b", "384", "-N", "", "-f", str(key)), check=True)
        public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
        key.with_suffix(".pub").write_text(public + "\n")
        pin = core.sha256(public.encode())
        for marker, valid in (
            (f"i4.bc250-recovery-ssh={pin}", True),
            ("", False),
            (f"i4.bc250-recovery-ssh={'0' * 64}", False),
        ):
            with self.subTest(marker=marker):
                (self.home / "entry").write_text(f"options init=/nix/store/test-system/init root=fstab {marker}\n")
                result = subprocess.run(
                    ("bash", "-c", script, "--", str(receiver), str(self.home)),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                if not valid:
                    self.assertIn("WARNING:", result.stderr)
                    self.assertIn("constants.nix", result.stderr)
                    self.assertIn(public, result.stderr)

    def test_recovery_provisions_missing_key_and_reuses_it(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
source "$1"
key_dir=$2
check_identity_partition() { :; }
identity_filesystem() { :; }
mktemp() {
    case "$2" in
        /run/i4-recovery-ssh.*) printf '%s\n' "$key_dir" ;;
        *) command mktemp "$@" ;;
    esac
}
mount() { echo "$4" >> "$key_dir/mount.log"; }
umount() { :; }
rmdir() { :; }
stat() {
    # Test files belong to the test process rather than to root.
    command stat "$@" | sed "s/^$EUID:/0:/"
}
recovery_identity rw
"""
        key = self.home / "ssh_host_ecdsa_key"
        public = key.with_suffix(".pub")
        for action in ("create", "reuse", "repair .pub"):
            with self.subTest(action=action):
                if action == "repair .pub":
                    public.unlink()
                (self.home / "mount.log").write_text("")
                result = subprocess.run(("bash", "-c", script, "--", str(receiver), str(self.home)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(public.read_text(), result.stdout)
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                mounts = (self.home / "mount.log").read_text().splitlines()
                self.assertEqual(mounts, ["ro,noload,nosuid,nodev,noexec"] + (
                    [] if action == "reuse" else ["rw,nosuid,nodev,noexec"]
                ))
                if action == "create":
                    original = key.read_bytes()
                else:
                    self.assertEqual(key.read_bytes(), original)

    @unittest.skipUnless(shutil.which("sfdisk"), "sfdisk required to test the GPT write")
    def test_recovery_creates_p4_only_in_the_free_gap(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
source "$1"
disk=$2
identity_device=${disk}4
lsblk() { echo 137216; }
partx() { :; }
udevadm() { :; }
create_identity_partition
"""
        disk = self.home / "disk"
        for length in (2048, 4096):
            with self.subTest(overlap=length == 4096):
                with disk.open("wb") as stream:
                    stream.truncate(160 * 1024**2)
                subprocess.run(("sfdisk", "--quiet", str(disk)), check=True, text=True,
                               input=f"label: gpt\nstart=2048,size=2048\nstart=4096,size={length}\nstart=137216,size=8192\n")
                def dump():
                    return subprocess.check_output(("sfdisk", "--dump", str(disk)), text=True)
                before = dump()
                args = ("bash", "-c", script, "--", str(receiver), str(disk))
                result = subprocess.run(args, capture_output=True, text=True)
                after = dump()
                if length == 2048:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(after.startswith(before))
                    self.assertIn('name="BC250 recovery SSH"', after.removeprefix(before))
                    self.assertNotEqual(subprocess.run(args, capture_output=True).returncode, 0)
                    self.assertEqual(dump(), after)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(after, before)

    def test_recovery_formats_only_an_unrecognized_blank_partition(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
source "$1"
identity_device=$2
check_identity_partition() { :; }
blkid() {
    case "${2:-}:$PROBE" in
        -o:existing) printf 'DEVNAME=%s\nTYPE=ext4\nLABEL=bc250-recovery\n' "$4" ;;
        -o:foreign) printf 'DEVNAME=%s\nTYPE=btrfs\nLABEL=data\n' "$4" ;;
        -o:ambiguous) return 8 ;;
        -o:signature) return 2 ;;
        "$identity_device":signature) return 0 ;;
        *) return 2 ;;
    esac
}
mkfs.ext4() { echo formatted >&2; }
ensure_identity_partition
"""
        disk = self.home / "p4"
        disk.touch()
        for probe in ("blank", "existing", "foreign", "ambiguous", "signature"):
            with self.subTest(probe=probe):
                result = subprocess.run(("bash", "-c", script, "--", str(receiver), str(disk)),
                                        env=dict(os.environ, PROBE=probe), capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, probe in ("blank", "existing"), result.stderr)
                self.assertEqual("formatted" in result.stderr, probe == "blank")

    def test_recovery_receiver_uses_matching_kernel_initrd_and_boot_options(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
source "$1"
bsdtar() {
    case "$3" in
        EFI/BOOT/grub.cfg)
            printf '  linux /boot//nix/store/test-linux/bzImage %s\n' "$BOOT_OPTIONS"
            printf '  initrd /boot//nix/store/test-initrd/initrd\n'
            ;;
        boot/nix/store/test-linux/bzImage) printf 'kernel' ;;
        boot/nix/store/test-initrd/initrd) printf 'initrd' ;;
        *) return 1 ;;
    esac
}
extract_boot fake.iso "$2" test-digest
"""
        for options, valid in (
            ("${isoboot} init=/nix/store/test-system/init root=fstab loglevel=4", True),
            ("${isoboot} init=/nix/store/test-system/init loglevel=4 root=fstab", True),
            ("${isoboot} init=/unknown root=fstab", False),
            ("${isoboot} init=/nix/store/test-system/init some_root=fstab", False),
        ):
            with self.subTest(valid=valid):
                result = subprocess.run(
                    ("bash", "-c", script, "--", str(receiver), str(self.home)),
                    env=dict(os.environ, BOOT_OPTIONS=options), text=True, capture_output=True,
                )
                if valid:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((self.home / "vmlinuz").read_bytes(), b"kernel")
                    self.assertEqual((self.home / "initrd").read_bytes(), b"initrd")
                    self.assertIn(f"options {options.removeprefix('${isoboot} ')}", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")

    def test_recovery_status_reads_mounted_iso_without_bsdtar(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        work = self.home / "status"
        scratch = work / "scratch"
        iso = scratch / "iso"
        store = scratch / "store"
        esp = work / "esp"
        for directory in (
            iso / "EFI/BOOT",
            iso / "boot/nix/store/test-linux",
            iso / "boot/nix/store/test-initrd",
            store / "test-system",
            store / "test-etc/etc/ssh/authorized_keys.d",
            esp / "loader/entries",
            esp / "nixos-recovery/digest",
        ):
            directory.mkdir(parents=True)
        (iso / "version.txt").write_text("26.11.test\n")
        (iso / "EFI/BOOT/grub.cfg").write_text(
            "  linux /boot//nix/store/test-linux/bzImage ${isoboot} init=/nix/store/test-system/init root=fstab\n"
            "  initrd /boot//nix/store/test-initrd/initrd\n"
        )
        (iso / "boot/nix/store/test-linux/bzImage").write_bytes(b"kernel")
        (iso / "boot/nix/store/test-initrd/initrd").write_bytes(b"initrd")
        (store / "test-keys").write_text("ssh-ed25519 AAAA test\n")
        (store / "test-system/etc").symlink_to("/nix/store/test-etc/etc")
        (store / "test-etc/etc/ssh/authorized_keys.d/ilma4").symlink_to("/nix/store/test-keys")
        (esp / "loader/entries/nixos-troubleshooting.conf").write_text(
            "title NixOS emergency recovery\n"
            "linux /nixos-recovery/digest/vmlinuz\n"
            "initrd /nixos-recovery/digest/initrd\n"
            "options init=/nix/store/test-system/init root=fstab\n"
        )
        (esp / "nixos-recovery/digest/vmlinuz").write_bytes(b"kernel")
        (esp / "nixos-recovery/digest/initrd").write_bytes(b"initrd")
        script = r"""
set -euo pipefail
source "$1"
work=$2
esp="$work/esp"
lock="$work/lock"
bsdtar() { echo "bsdtar should not be called" >&2; return 99; }
flock() { :; }
check_partition() { :; }
check_esp() { :; }
matches_recovery_identity() { :; }
mktemp() { printf '%s\n' "$work/scratch"; }
mkdir() { :; }
mount() { :; }
umount() { :; }
rmdir() { :; }
read_status
"""
        for initrd_bytes, expected in ((b"initrd", "match"), (b"stale", "mismatch")):
            with self.subTest(expected=expected):
                (esp / "nixos-recovery/digest/initrd").write_bytes(initrd_bytes)
                result = subprocess.run(
                    ("bash", "-c", script, "--", str(receiver), str(work)),
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"26.11.test\n{expected}\nssh-ed25519 AAAA test\n",
                )
                self.assertEqual(sorted(p.name for p in scratch.iterdir()), ["iso", "store"])

    def test_recovery_device_probes_are_consolidated(self):
        receiver = core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh"
        script = r"""
set -euo pipefail
source "$1"
log=$2
device=$3
identity_device=$4
# Override -b check using a helper wrapper function via command substitution tests.
blockdev() {
    if [[ $2 == "$device" ]]; then echo 4294967296; else echo "$identity_size"; fi
}
lsblk() {
    printf 'lsblk %s\n' "$*" >> "$log"
    case $4 in
        "$device")
            printf 'PARTUUID="%s" PARTLABEL="NixOS recovery" MOUNTPOINTS="" RO="0"\n' "$partuuid" ;;
        "$identity_device")
            printf 'PARTUUID="%s" PARTLABEL="%s" MOUNTPOINTS=""\n' "$identity_uuid" "$identity_partlabel" ;;
    esac
}
blkid() {
    printf 'blkid %s\n' "$*" >> "$log"
    case $4 in
        "$device")
            printf 'DEVNAME=%s\nLABEL=%s\nTYPE=iso9660\n' "$device" "$label" ;;
        "$identity_device")
            printf 'DEVNAME=%s\nTYPE=ext4\nLABEL=%s\n' "$identity_device" "$identity_label" ;;
    esac
}
read_lsblk "$device" PARTUUID,PARTLABEL,MOUNTPOINTS,RO
[[ $LSBLK_PARTUUID == "$partuuid" && $LSBLK_PARTLABEL == 'NixOS recovery' &&
   -z $LSBLK_MOUNTPOINTS && $LSBLK_RO == 0 ]]
read_blkid "$device"
[[ $BLKID_LABEL == "$label" && $BLKID_TYPE == iso9660 ]]
read_lsblk "$identity_device" PARTUUID,PARTLABEL,MOUNTPOINTS
[[ $LSBLK_PARTUUID == "$identity_uuid" && $LSBLK_PARTLABEL == "$identity_partlabel" &&
   -z $LSBLK_MOUNTPOINTS ]]
identity_filesystem
"""
        log = self.home / "calls.log"
        result = subprocess.run(
            ("bash", "-c", script, "--", str(receiver), str(log), "/dev/fake3", "/dev/fake4"),
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            log.read_text().splitlines(),
            [
                "lsblk -dnP -o PARTUUID,PARTLABEL,MOUNTPOINTS,RO /dev/fake3",
                "blkid -p -o export /dev/fake3",
                "lsblk -dnP -o PARTUUID,PARTLABEL,MOUNTPOINTS /dev/fake4",
                "blkid -p -o export /dev/fake4",
            ],
        )
        # Unexpected trailing garbage in lsblk output must be rejected.
        bad = subprocess.run(
            ("bash", "-c", 'source "$1"; lsblk() { echo "PARTUUID=\\"ok\\" garbage"; }; read_lsblk /dev/x PARTUUID',
             "--", str(receiver)),
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad.returncode, 0)


class BC250ReceiverTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("bc250_receive", core.ROOT / "hosts/bc250/receive.py")
        self.receiver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.receiver)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_package_transaction_stamps_only_verified_builds(self):
        r = self.receiver
        packages = json.loads(bc250.bc250_bundle()[1]["system"])["packages"]
        versions = {name: f"{name} 1-1" for name in packages}

        def build(stage, name, files):
            return stage / f"{name}.pkg.tar.zst", versions[name]

        def query_installed(args, *, text, capture_output):
            self.assertEqual(args, ["/usr/bin/pacman", "-Q", *sorted(packages)])
            self.assertTrue(text and capture_output)
            installed = [versions[name] for name in args[2:] if versions[name] is not None]
            return subprocess.CompletedProcess(args, int(len(installed) != len(packages)),
                                               stdout="\n".join(installed), stderr="")

        with (patch.object(r, "package_identity", side_effect=lambda op, name: versions.get(name)),
              patch.object(r, "build_package", side_effect=build),
              patch.object(r.subprocess, "run", side_effect=query_installed) as run,
              patch.object(r.tempfile, "TemporaryDirectory", return_value=nullcontext(str(self.root)))):
            pending = r.plan_packages(self.root, packages)
            self.assertEqual(set(pending), set(packages))
            run.assert_called_once()
            run.side_effect = subprocess.CalledProcessError(1, "pacman")
            with self.assertRaises(subprocess.CalledProcessError):
                r.install_packages(pending)
            self.assertFalse((self.root / r.SYSTEM_STATE).exists())
            run.side_effect = None
            with (patch.object(r, "package_identity", return_value=None),
                  self.assertRaisesRegex(ValueError, "pacman did not install")):
                r.install_packages(pending)
            self.assertFalse((self.root / r.SYSTEM_STATE).exists())
            run.reset_mock()
            r.install_packages(pending)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], [
                r.PACMAN, "-U", "--noconfirm", "--ask=4",
                *(str(self.root / f"{name}.pkg.tar.zst") for name in packages),
            ])
            run.side_effect = query_installed
            self.assertEqual(r.plan_packages(self.root, packages), {})
            name = "gamescope-dmabuf-extent"
            for identity in (None, f"{name} 2-1"):
                with patch.dict(versions, {name: identity}):
                    self.assertEqual(list(r.plan_packages(self.root, packages)), [name])
            packages[name]["wayland-dmabuf-extent.patch"] = "bmV3"
            self.assertEqual(list(r.plan_packages(self.root, packages)), [name])

    def test_only_changed_paths_are_replaced_and_backed_up(self):
        old = self.root / ".config/sway/config"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        old.chmod(0o600)
        unmanaged = old.with_name("unmanaged")
        unmanaged.touch()
        mask = self.root / ".config/systemd/user/test.service"
        mask.parent.mkdir(parents=True)
        mask.symlink_to("old.service")
        files = {
            ".config/sway/config": {"mode": 0o644, "data": "bmV3"},
            ".config/systemd/user/test.service": {"link": "/dev/null"},
            ".local/bin/helper": {"mode": 0o755, "data": "IyEvYmluL3NoCg=="},
        }
        changes = self.receiver.payload_files(self.root, "home", files)
        with patch.object(self.receiver.subprocess, "run"):
            result = self.receiver.apply(self.root, "home", changes, [])
        self.assertEqual(result["updated"], 3)
        backup = Path(result["backup"])
        saved = backup / ".config/sway/config"
        self.assertEqual(saved.read_bytes(), b"old")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(os.readlink(backup / ".config/systemd/user/test.service"), "old.service")
        self.assertFalse((backup / ".local/bin/helper").exists())
        self.assertEqual(json.loads((backup / "paths.json").read_text()), [str(path) for path in changes])
        self.assertTrue(unmanaged.exists())
        self.assertEqual(self.receiver.payload_files(self.root, "home", files), {})

    def test_system_apply_starts_managed_tt_after_reload_even_without_file_changes(self):
        r = self.receiver
        files = {r.TT_ENABLEMENT: {"link": r.TT_VENDOR_UNIT}}
        self.assertFalse(r.manages_tt_governor("home", files))
        with patch.object(r.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0),
            subprocess.CompletedProcess([], 3),
            subprocess.CompletedProcess([], 0),
        ]) as run:
            r.apply(self.root, "system", {}, [], start_tt=r.manages_tt_governor("system", files))
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [r.SYSTEMCTL, "daemon-reload"],
            [r.SYSTEMCTL, "is-active", "--quiet", r.TT_GOVERNOR],
            [r.SYSTEMCTL, "start", r.TT_GOVERNOR],
        ])

    def test_system_apply_does_not_start_running_tt(self):
        r = self.receiver
        with patch.object(r.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            r.apply(self.root, "system", {}, [], start_tt=True)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [r.SYSTEMCTL, "daemon-reload"],
            [r.SYSTEMCTL, "is-active", "--quiet", r.TT_GOVERNOR],
        ])

    def test_unmanaged_tt_is_neither_checked_nor_started(self):
        r = self.receiver
        start_tt = r.manages_tt_governor("system", {})
        with patch.object(r.subprocess, "run") as run:
            self.assertEqual(r.inactive_services(start_tt), [])
            run.assert_not_called()
            r.apply(self.root, "system", {}, [], start_tt=start_tt)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [r.SYSTEMCTL, "daemon-reload"],
        ])

    def test_refuses_unsafe_destinations(self):
        entry = {"mode": 0o644, "data": "eA=="}
        (self.root / ".config").symlink_to("/tmp")
        for path in (".config/file", ".local/../../etc/passwd", "etc/passwd"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.receiver.payload_files(self.root, "home", {path: entry})
        directory = self.root / ".local/dir"
        directory.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "refusing to replace non-file"):
            self.receiver.payload_files(self.root, "home", {".local/dir": entry})

    def test_q36_autostart_removal_is_planned_and_rejected_from_tree(self):
        r = self.receiver
        wants = self.root / r.Q36_ENABLEMENT
        self.assertEqual(r.planned_removals(self.root, "home"), [])
        self.assertEqual(r.planned_removals(self.root, "system"), [])
        with self.assertRaisesRegex(ValueError, "autostart is disabled"):
            r.payload_files(self.root, "system", {r.Q36_ENABLEMENT: {"link": "../q36-muse.service"}})
        wants.parent.mkdir(parents=True)
        wants.symlink_to("../q36-muse.service")
        self.assertEqual(r.planned_removals(self.root, "system"), [wants])

    def test_system_apply_removes_q36_enablement_and_stops_running_service(self):
        r = self.receiver
        wants = self.root / r.Q36_ENABLEMENT
        wants.parent.mkdir(parents=True)
        wants.symlink_to("../q36-muse.service")
        with patch.object(r.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0),  # daemon-reload
            subprocess.CompletedProcess([], 0),  # is-active: running
            subprocess.CompletedProcess([], 0),  # stop
        ]) as run:
            result = r.apply(self.root, "system", {}, [], removals=r.planned_removals(self.root, "system"))
        self.assertEqual(result["updated"], 1)
        self.assertFalse(wants.exists())
        self.assertFalse(wants.is_symlink())
        backup = Path(result["backup"])
        self.assertEqual(os.readlink(backup / wants.relative_to(self.root)), "../q36-muse.service")
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [r.SYSTEMCTL, "daemon-reload"],
            [r.SYSTEMCTL, "is-active", "--quiet", "q36-muse.service"],
            [r.SYSTEMCTL, "stop", "q36-muse.service"],
        ])
        # Once removed, a later apply leaves a manually started service alone.
        with patch.object(r.subprocess, "run") as run:
            self.assertEqual(r.planned_removals(self.root, "system"), [])
            r.apply(self.root, "system", {}, [])
        self.assertEqual([call.args[0] for call in run.call_args_list], [[r.SYSTEMCTL, "daemon-reload"]])

    def test_q36_plan_reports_pending_build_until_artifacts_match_pin(self):
        r = self.receiver
        self.assertRegex(r.Q36_REVISION, r"^[0-9a-f]{40}$")
        self.assertTrue(r.Q36_SOURCE_URL.endswith(f"/{r.Q36_REVISION}.tar.gz"))
        key, build_pending, _, _ = r.q36_plan(self.root)
        self.assertEqual(len(key), 64)
        self.assertTrue(build_pending)
        self.assertEqual(r.q36_key(), key)
        with patch.object(r, "Q36_REVISION", "0" * 40):
            self.assertNotEqual(r.q36_key(), key)
        artifacts = {
            f"{r.Q36_INSTALL}/q36-server": b"server",
            f"{r.Q36_INSTALL}/vulkan/x.spv": b"shader",
        }
        for rel, data in artifacts.items():
            r.replace(self.root / rel, (data, 0o755 if rel.endswith("q36-server") else 0o644))
        manifest = "".join(f"{r.sha256(data)}  {rel}\n" for rel, data in sorted(artifacts.items())).encode()
        r.replace(self.root / r.Q36_STAMP, ((key + "\n").encode(), 0o644))
        r.replace(self.root / r.Q36_MANIFEST, (manifest, 0o644))
        self.assertFalse(r.q36_plan(self.root)[1])
        r.replace(self.root / f"{r.Q36_INSTALL}/q36-server", (b"drifted", 0o755))
        self.assertTrue(r.q36_plan(self.root)[1])

    def test_q36_extract_strips_top_directory_and_preserves_executable_bits(self):
        r = self.receiver
        top = f"q36-{r.Q36_REVISION}"
        def write_tarball(path, entries):
            with tarfile.open(path, "w:gz") as bundle:
                for name, data, mode, kind in entries:
                    info = tarfile.TarInfo(name)
                    info.mode = mode
                    if kind == "dir":
                        info.type = tarfile.DIRTYPE
                        bundle.addfile(info)
                    elif kind == "symlink":
                        info.type = tarfile.SYMTYPE
                        info.linkname = "/etc/passwd"
                        bundle.addfile(info)
                    else:
                        info.size = len(data)
                        bundle.addfile(info, io.BytesIO(data))
        archive = self.root / "q36.tar.gz"
        write_tarball(archive, [
            (top + "/", None, 0o755, "dir"),
            (top + "/glslc", b"#!/bin/sh\n", 0o775, "file"),
            (top + "/Makefile", b"all:\n", 0o644, "file"),
            (top + "/vulkan/x.spv", b"shader", 0o644, "file"),
        ])
        src = self.root / "q36-src"
        r.extract_q36_source(archive, src)
        self.assertEqual((src / "glslc").read_bytes(), b"#!/bin/sh\n")
        self.assertEqual((src / "glslc").stat().st_mode & 0o777, 0o755)
        self.assertEqual((src / "Makefile").stat().st_mode & 0o777, 0o644)
        self.assertEqual((src / "vulkan/x.spv").read_bytes(), b"shader")
        bad = {
            "wrong top directory": [(f"q36-{'0' * 40}/glslc", b"x", 0o644, "file")],
            "path traversal": [(top + "/../evil", b"x", 0o644, "file")],
            "symlink": [(top + "/glslc", None, 0o777, "symlink"),
                        (top + "/Makefile", b"all:\n", 0o644, "file")],
            "missing glslc": [(top + "/Makefile", b"all:\n", 0o644, "file")],
        }
        for label, entries in bad.items():
            with self.subTest(label):
                write_tarball(archive, entries)
                with self.assertRaises(ValueError):
                    r.extract_q36_source(archive, self.root / "bad")

    def test_q36_download_verifies_size_and_sha256(self):
        r = self.receiver
        payload = b"pinned q36 tarball"
        def fake_curl(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_bytes(payload)
            return subprocess.CompletedProcess(command, 0)
        with (patch.object(r, "Q36_SOURCE_SHA256", r.sha256(payload)),
              patch.object(r, "Q36_SOURCE_SIZE", len(payload)),
              patch.object(r.subprocess, "run", side_effect=fake_curl) as run):
            stage = self.root / "stage"
            stage.mkdir()
            archive = r.download_q36_source(stage)
            self.assertEqual(archive.read_bytes(), payload)
            self.assertEqual(run.call_args.args[0][-1], r.Q36_SOURCE_URL)
        with (patch.object(r, "Q36_SOURCE_SHA256", r.sha256(payload)),
              patch.object(r, "Q36_SOURCE_SIZE", len(payload)),
              patch.object(r.subprocess, "run", side_effect=lambda cmd, **kw: (
                  Path(cmd[cmd.index("-o") + 1]).write_bytes(b"corrupt"),
                  subprocess.CompletedProcess(cmd, 0))[1])):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                r.download_q36_source(stage)
            self.assertFalse((stage / "q36.tar.gz").exists())

    def test_build_stamp_detects_source_and_binary_drift(self):
        sources = {name: "eA==" for name in self.receiver.BUILDS}
        for _, _, _, binary, stamp, key in self.receiver.plan_builds(self.root, sources):
            self.receiver.replace(binary, (b"built", 0o755))
            self.receiver.replace(stamp, (self.receiver.build_stamp(key, b"built"), 0o644))
        self.assertEqual(self.receiver.plan_builds(self.root, sources), [])
        name, other = sources
        self.receiver.replace(self.root / self.receiver.BUILDS[name][0], (b"other", 0o755))
        self.assertEqual([build[0] for build in self.receiver.plan_builds(self.root, sources)], [name])
        sources[other] = "eQ=="
        self.assertEqual([build[0] for build in self.receiver.plan_builds(self.root, sources)], [name, other])


if __name__ == "__main__":
    unittest.main()
