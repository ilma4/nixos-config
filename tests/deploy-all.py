#!/usr/bin/env python3

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import lzma
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils"))
from deploy_mux import worker_state


spec = importlib.util.spec_from_file_location(
    "deploy_all", Path(__file__).resolve().parents[1] / "utils" / "deploy-all.py"
)
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)

REVISION = "a" * 40


def device_key(byte):
    kind = b"ssh-ed25519"
    blob = len(kind).to_bytes(4, "big") + kind + (32).to_bytes(4, "big") + byte * 32
    return f"{kind.decode()} {deploy.base64.b64encode(blob).decode()}"


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.cache_file = self.home / "status.json"
        # Run worker entry points in this interpreter so deployment commands
        # remain mocked. The dashboard integration tests use real subprocesses.
        def inline_workers(commands, deps, history, *, groups):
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
        self.enterContext(patch.object(deploy, "nas_uses_laptop", return_value=False))
        self.enterContext(patch.object(deploy, "audit_targets", return_value=()))

    @unittest.skipUnless(deploy.shutil.which("jj"), "requires Jujutsu")
    def test_revision_workspace_uses_committed_files_and_leaves_dirty_checkout_alone(self):
        def verify_flake(flake, revision, content):
            self.assertTrue(flake.startswith("git+file://"))
            self.assertTrue(flake.endswith("?ref=HEAD"))
            if deploy.shutil.which("nix"):
                self.assertEqual(deploy.output(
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
            with self.subTest(mode=mode), patch.object(deploy, "ROOT", source):
                deploy.run("jj", "git", "init", f"--{mode}", stdout=subprocess.DEVNULL)
                config.write_text("selected revision\n")
                deploy.run("jj", "commit", "-m", "workspace test", stdout=subprocess.DEVNULL)
                expected = deploy.parent_revision()
                config.write_text("newer revision\n")
                deploy.run("jj", "commit", "-m", "newer revision", stdout=subprocess.DEVNULL)
                current = deploy.parent_revision()
                repository = Path(deploy.jj("git", "root")).resolve()
                config.write_text("uncommitted edit\n")
                with deploy.flake_ref(current) as flake:
                    verify_flake(flake, current, "newer revision")
                with self.assertRaisesRegex(deploy.DeployError, "test failure"):
                    with deploy.revision_workspace("@--"):
                        workspace = deploy.ROOT
                        self.assertNotEqual(workspace, source)
                        self.assertTrue((workspace / ".jj").exists())
                        self.assertTrue((workspace / ".git").is_file())
                        self.assertEqual(deploy.clean_revision(), expected)
                        self.assertEqual((workspace / "config").read_text(), "selected revision\n")
                        self.assertEqual(deploy.terraform_environment()["I4_TAILSCALE_STATE_FILE"],
                                         str(source / "infra" / "tailscale" / "terraform.tfstate"))
                        with deploy.flake_ref(expected) as flake:
                            self.assertEqual(flake, f"git+{workspace.as_uri()}?ref=HEAD")
                            verify_flake(flake, expected, "selected revision")
                        raise deploy.DeployError("test failure")
                self.assertEqual(deploy.ROOT, source)
                self.assertFalse(workspace.exists())
                self.assertNotIn(workspace.parent.name, deploy.jj("workspace", "list"))
                self.assertFalse(list((repository / "worktrees").glob("*")))
                self.assertEqual(deploy.parent_revision(), current)
                self.assertEqual(config.read_text(), "uncommitted edit\n")

    def test_parent_flag_forwards_parent_revision_and_status_options(self):
        with (
            patch.object(sys, "argv", ["deploy-all.py", "--parent", "status", "--refresh"]),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy, "revision_workspace", return_value=deploy.nullcontext()) as workspace,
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
                patch.object(deploy, "cache_file", return_value=self.cache_file),
                patch.object(deploy, "deploy", return_value=0) as rollout,
            ):
                self.assertEqual(deploy.main(), 0)
                rollout.assert_called_once_with(selection, self.cache_file, {}, yes=False, refresh=True)

    def test_local_deployment_uses_git_worktree_head_and_reports_running_revision(self):
        (self.home / ".git").mkdir()
        flake = f"git+{self.home.as_uri()}?ref=HEAD"
        running = "b" * 40
        with (
            patch.object(deploy, "ROOT", self.home),
            patch.object(deploy, "check_revision"),
            patch.object(deploy.socket, "gethostname", return_value="msi-modern"),
            patch.object(deploy, "run") as run,
            patch.object(deploy, "output", return_value=running) as output,
        ):
            for system, rebuild, host in (("Linux", "nixos-rebuild", "msi-modern"),
                                          ("Darwin", "darwin-rebuild", "quicksilver")):
                with self.subTest(system=system), patch.object(deploy.platform, "system", return_value=system):
                    self.assertEqual(deploy.deploy_host(deploy.LOCAL, REVISION), running)
                    run.assert_called_with("sudo", rebuild, "switch", "--no-update-lock-file",
                                           "--flake", f"{flake}#{host}")
                    output.assert_called_with(deploy.REVISION)

    def test_publish_uses_commit_id_rewritten_by_sign_on_push(self):
        signed = "b" * 40
        # No upstream changes; signing rewrote the ID but not the change or its tree.
        with (
            patch.object(deploy, "clean_revision", side_effect=(REVISION, signed)),
            patch.object(deploy, "jj", side_effect=("", "same-change", "same-change", "")),
            patch.object(deploy, "revision_at", return_value=signed) as revision_at,
            patch.object(deploy, "run"),
        ):
            self.assertEqual(deploy.publish(REVISION), signed)
        revision_at.assert_called_once_with("main@origin")

    def test_publish_rejects_rewritten_contents(self):
        with (
            patch.object(deploy, "clean_revision", side_effect=(REVISION, "b" * 40)),
            patch.object(deploy, "jj", side_effect=("", "same-change", "same-change", "M file")),
            patch.object(deploy, "run"),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "contents changed while pushing"):
                deploy.publish(REVISION)

    def test_publish_rejects_mismatched_remote_revision(self):
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "revision_at", return_value="b" * 40),
            patch.object(deploy, "run"),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "does not match origin/main"):
                deploy.publish(REVISION)

    def test_rebase_requires_new_plan_before_pushing(self):
        with (
            patch.object(deploy, "check_revision"),
            patch.object(deploy, "clean_revision", return_value="b" * 40),
            patch.object(deploy, "jj", side_effect=("upstream changed", "", "")),
            patch.object(deploy, "confirm", return_value=True),
            patch.object(deploy, "run") as run,
        ):
            with self.assertRaisesRegex(deploy.DeployError, "review the new deployment plan"):
                deploy.prepare_publish(REVISION)
        self.assertEqual([call.args[1] for call in run.call_args_list], ["git", "rebase"])

    def test_recovery_only_offered_for_known_release_or_key_changes(self):
        inputs = {"release": "26.11", "keys": "new", "destination": "bc250:new"}
        recovery = deploy.Job("recovery", inputs, lambda: None)
        self.assertFalse(deploy.offer_reason(recovery, None))
        self.assertFalse(deploy.offer_reason(recovery, {"inputs": inputs}))
        self.assertFalse(deploy.offer_reason(recovery, {"inputs": dict(inputs, destination="old")}))
        self.assertEqual(deploy.offer_reason(recovery, {"inputs": dict(inputs, release="26.05")}),
                         "release")
        self.assertEqual(deploy.offer_reason(recovery, {"inputs": dict(inputs, keys="old")}), "keys")

    def test_hosts_yes_deploys_only_pending_hosts(self):
        self.enterContext(patch.object(deploy, "prepare_publish"))
        cache = {}
        def live(job, _entry):
            return ("deployed", "") if job.name == "quicksilver" else ("pending", "old")

        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish", return_value=REVISION),
            patch.object(deploy.sys.stdin, "isatty", return_value=False),
            patch.object(deploy, "deploy_host", return_value=REVISION) as host,
            patch.object(deploy, "extra_job", side_effect=lambda name, _: deploy.Job(
                name, {"system": "new"}, lambda: "files updated")) as extra,
            patch.object(deploy, "live_status", side_effect=live),
        ):
            self.assertEqual(deploy.deploy("hosts", self.cache_file, cache, yes=True), 0)
        self.assertEqual([call.args[0] for call in host.call_args_list], list(deploy.NIX_HOSTS[:-1]))
        self.assertTrue(all(call.args[0] == deploy.BC250_JOB for call in extra.call_args_list))
        saved = deploy.load_cache(self.cache_file)
        self.assertEqual(set(saved), set(deploy.HOSTS))
        self.assertEqual(saved, cache)
        self.assertNotIn("deployed_at", saved["quicksilver"])
        self.assertEqual(saved[deploy.BC250_JOB]["inputs"], {"system": "new"})
        for name in deploy.NIX_HOSTS[:-1]:
            entry = saved[name]
            self.assertEqual(entry["inputs"], {"revision": REVISION})
            self.assertRegex(entry["deployed_at"], r"^\d{4}-\d{2}-\d{2}T.*\+00:00$")

    def test_nas_probe_falls_back_to_overlay_host(self):
        lan = (*deploy.PROBE_SSH, "ilma4@nas.local")
        overlay = (*deploy.PROBE_SSH, "ilma4@nas")
        with patch.object(deploy, "probe", side_effect=[
            deploy.TargetUnavailable("Connection refused"), SimpleNamespace(stdout=REVISION + "\n"),
        ]) as probe:
            self.assertEqual(deploy.nas_probe(deploy.REVISION), (overlay, REVISION))
        self.assertEqual([call.args for call in probe.call_args_list], [
            (*lan, deploy.REVISION), (*overlay, deploy.REVISION),
        ])

    def test_nas_deploy_reports_both_ssh_errors_without_switching(self):
        with (
            patch.object(deploy, "probe", side_effect=[
                deploy.TargetUnavailable("Permission denied"), deploy.TargetUnavailable("Connection refused"),
            ]),
            patch.object(deploy, "run") as run,
        ):
            with self.assertRaisesRegex(
                deploy.TargetUnavailable, r"nas\.local: Permission denied; nas: Connection refused",
            ):
                deploy.deploy_host("nas", REVISION)
        run.assert_not_called()

    def test_nas_waits_only_for_a_reachable_selected_builder(self):
        laptop = "local:msi-modern"
        jobs = [deploy.Job(name, {}, lambda: None) for name in (laptop, "nas")]
        for reachable in (True, False):
            with (
                self.subTest(reachable=reachable),
                patch.object(deploy, "LOCAL", laptop),
                patch.object(deploy, "NIX_HOSTS", (laptop, "nas")),
                patch.object(deploy, "prepare_publish"),
                patch.object(deploy, "nas_uses_laptop", return_value=reachable),
                patch.object(deploy, "multiplex", return_value={}) as mux,
            ):
                deploy.execute_plan(jobs, REVISION, self.cache_file, {}, [], self.home)
                deps = mux.call_args.args[1]
                self.assertEqual(deps["nas"], [deploy.PUSH, laptop] if reachable else [deploy.PUSH])

    def test_device_file_changed_after_review_is_not_modified(self):
        old, new = device_key(b"a"), device_key(b"b")
        with (
            patch.object(deploy, "live_authorized_keys", side_effect=[old, new]),
            patch.object(deploy, "confirm", return_value=True),
            patch.object(deploy, "run") as run,
            patch.object(deploy, "replace_authorized_keys") as replace,
        ):
            review = deploy.review_keys("bc250-keys", "bc250", {new: ""})
            with self.assertRaisesRegex(deploy.DeployError, "changed since review"):
                deploy.deploy_keys("bc250-keys", "bc250", None, {new: ""}, review)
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
                patch.object(deploy, "clean_revision", return_value=REVISION),
                patch.object(deploy, "extra_job", side_effect=lambda name, _: deploy.Job(name, {})),
                patch.object(deploy, "execute_plan", return_value=0) as execute,
            ):
                deploy.deploy_targets(selection, self.cache_file, {}, False, [])
                self.assertEqual(tuple(job.name for job in execute.call_args.args[0]), names)

    def test_device_cleanup_waits_for_add_and_keeps_unapproved_duplicates(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        # As in ADD_KEYS, adding a key can terminate a previously unterminated line.
        original = f"# comment\n{extra}\n{extra}"
        current = original

        def append(*args, input, **kwargs):
            nonlocal current
            current += "\n" + input

        with (
            patch.object(deploy, "public_keys", return_value={desired: ""}),
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "live_authorized_keys", side_effect=lambda name: current),
            patch.object(deploy, "confirm", side_effect=(True, False)) as confirm,
            patch.object(deploy, "run", side_effect=append) as run,
            patch.object(deploy, "replace_authorized_keys") as replace,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            add = deploy.extra_job("bc250-keys", REVISION)
            cleanup = deploy.extra_job("bc250-keys-remove-extra", REVISION)
            # Reverse input order to ensure ordering comes from the dependency.
            self.assertEqual(deploy.execute_plan(
                [cleanup, add], REVISION, self.cache_file, {}, [], self.home,
            ), 0)
        self.assertEqual(deploy.multiplex.call_args.args[1], {cleanup.name: [add.name], add.name: []})
        self.assertEqual(confirm.call_count, 2)
        self.assertEqual(run.call_args.kwargs["input"], f"{desired}\n")
        replace.assert_called_once_with("bc250-keys", deploy.BC250, None, current, f"# comment\n{extra}\n{desired}\n")
        self.assertEqual(set(deploy.load_cache(self.cache_file)), {add.name, cleanup.name})

    def test_device_cleanup_refuses_missing_configured_keys_or_changed_extras(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        for before_apply, error in (
            (f"{extra}\n", "Could not verify the configured keys"),
            (f"{desired}\n{extra} updated comment\n", "changed since review"),
        ):
            with (
                self.subTest(error=error),
                patch.object(deploy, "live_authorized_keys", side_effect=[f"{desired}\n{extra}\n", before_apply]),
                patch.object(deploy, "confirm", return_value=True),
                patch.object(deploy, "replace_authorized_keys") as replace,
            ):
                review = deploy.review_keys("bc250-keys", "bc250", {desired: ""}, remove_extra=True)
                with self.assertRaisesRegex(deploy.DeployError, error):
                    deploy.remove_extra_keys("bc250-keys", "bc250", None, {desired: ""}, review)
                replace.assert_not_called()

    def test_deploy_schedules_parallel_checks_then_approved_jobs(self):
        events = []

        def fake_extra(name, _revision):
            return deploy.Job(name, {"keys": "new"}, lambda: events.append(("apply", name)))

        def live(job, _entry):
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
            patch.object(deploy, "prepare_publish"),
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish", side_effect=publish),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy, "deploy_host", side_effect=host),
            patch.object(deploy, "extra_job", side_effect=fake_extra),
            patch.object(deploy, "live_status", side_effect=live),
            patch.object(deploy, "confirm", side_effect=approve),
        ):
            self.assertEqual(deploy.deploy("deploy", self.cache_file, {}), 0)
        checks_run, apply_run = deploy.multiplex.call_args_list
        self.assertEqual(checks_run.args[1], {name: [] for name in (*deploy.HOSTS, *deploy.EXTRAS)})
        self.assertEqual(apply_run.args[1], {deploy.PUSH: [], "nas": [deploy.PUSH], "keenetic-keys": [deploy.PUSH]})
        checks = [("check", name) for name in (*deploy.HOSTS, *deploy.EXTRAS)]
        prompts = [("ask", name) for name in (*deploy.HOSTS, *deploy.EXTRAS[:-1]) if name != "quicksilver"]
        self.assertEqual(events, [*checks, *prompts, ("push", "main"),
                                  ("apply", "nas"), ("apply", "keenetic-keys")])

    def test_explicit_bc250_deploys_without_nix_or_push(self):
        response = SimpleNamespace(stdout='{"updated": 1, "backup": null}')
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish") as publish,
            patch.object(deploy, "public_keys") as keys,
            patch.object(deploy, "probe", return_value=response) as ssh,
        ):
            self.assertEqual(deploy.deploy("bc250", self.cache_file, {}), 0)
        publish.assert_not_called()
        keys.assert_not_called()
        system, home = ssh.call_args_list
        self.assertEqual(system.args[:-1], (*deploy.PROBE_SSH, "--", deploy.BC250))
        self.assertEqual(home.args[:-1], system.args[:-1])
        self.assertEqual(shlex.split(system.args[-1])[:5], ["sudo", "-n", "/usr/bin/python", "-I", "-c"])
        self.assertEqual(shlex.split(home.args[-1])[:3], ["/usr/bin/python", "-I", "-c"])
        self.assertEqual(shlex.split(system.args[-1])[-2:], ["apply", "system"])
        self.assertEqual(shlex.split(home.args[-1])[-2:], ["apply", "home"])
        files = json.loads(system.kwargs["input"])["files"]
        self.assertEqual(files["etc/systemd/zram-generator.conf"], {"link": "/dev/null"})
        units = "etc/systemd/system"
        governor = "cyan-skillfish-governor.service"
        self.assertEqual(files[f"{units}/default.target.wants/{governor}"],
                         {"link": f"/usr/lib/systemd/system/{governor}"})
        drop_in = files[f"{units}/{governor}.d/local.conf"]
        self.assertIn(b"Conflicts=cyan-skillfish-governor-smu.service",
                      deploy.base64.b64decode(drop_in["data"]))
        self.assertIn(b"[bc250-cachyos]", deploy.base64.b64decode(files["etc/pacman.conf"]["data"]))
        home_files = json.loads(home.kwargs["input"])["files"]
        self.assertEqual(home_files[".config/sway/status.sh"]["mode"], 0o755)
        profile = ".local/share/color/icc/Dell_U2725QE_DisplayP3_v2.icm"
        self.assertEqual(home_files[profile]["mode"], 0o600)
        archive = deploy.ROOT / "hosts/msi-modern" / f"{Path(profile).name}.xz"
        self.assertEqual(deploy.base64.b64decode(home_files[profile]["data"]),
                         lzma.decompress(archive.read_bytes()))
        entry = deploy.load_cache(self.cache_file)["bc250"]
        self.assertEqual(entry["source_revision"], REVISION)
        self.assertEqual(entry["inputs"]["home"], deploy.sha256(home.kwargs["input"].encode()))

    def test_bc250_live_status_checks_both_file_trees(self):
        job = deploy.target_job(deploy.BC250_JOB, REVISION)
        with patch.object(deploy, "bc250_request", side_effect=(
            {"drift": []}, {"drift": ["/home/ilma4/.config/sway/config"]},
        )) as request:
            self.assertEqual(deploy.live_status(job, {}), (
                "pending", "1 file(s) differ: /home/ilma4/.config/sway/config",
            ))
        self.assertEqual([call.args[:2] for call in request.call_args_list],
                         [("check", "system"), ("check", "home")])

    def test_bc250_inactive_governor_is_pending_without_file_drift(self):
        with patch.object(deploy, "bc250_request", side_effect=(
            {"drift": [], "inactive": ["cyan-skillfish-governor.service"]}, {"drift": []},
        )):
            self.assertEqual(deploy.live_bc250(), (
                "pending", "inactive: cyan-skillfish-governor.service",
            ))

    def test_all_declined_or_noninteractive_never_pushes(self):
        for interactive in (True, False):
            with (
                patch.object(deploy, "clean_revision", return_value=REVISION),
                patch.object(deploy, "publish") as publish,
                patch.object(deploy.sys.stdin, "isatty", return_value=interactive),
                patch.object(deploy, "live_status", return_value=("pending", "old")),
                patch.object(deploy, "confirm", return_value=False),
                patch.object(deploy, "apply_job") as apply,
            ):
                if interactive:
                    self.assertEqual(deploy.deploy("hosts", self.cache_file, {}), 0)
                else:
                    with self.assertRaisesRegex(deploy.DeployError, "Use a terminal"):
                        deploy.deploy("hosts", self.cache_file, {})
            publish.assert_not_called()
            apply.assert_not_called()

    def test_selecting_only_an_extra_does_not_push(self):
        extra = deploy.Job("keenetic-keys", {"keys": "desired"}, lambda: None)
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "deployment_plan", return_value=[extra]),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy, "confirm", return_value=True),
            patch.object(deploy, "publish") as publish,
            patch.object(deploy, "apply_job", return_value="updated") as apply,
        ):
            cache = {}
            self.assertEqual(deploy.deploy(None, self.cache_file, cache), 0)
        publish.assert_not_called()
        apply.assert_called_once()
        self.assertEqual(apply.call_args.args, (extra.name, extra.desired, REVISION, self.cache_file, cache, None))

    def test_selected_github_keys_are_deployed_before_publishing_hosts(self):
        self.enterContext(patch.object(deploy, "prepare_publish"))
        events = []
        jobs = [
            deploy.Job("nas", {}, lambda: None),
            deploy.Job("github-keys", {}, lambda: None),
            deploy.Job("github-keys-remove-extra", {}, lambda: None),
        ]
        published = "b" * 40

        def push(revision):
            events.append(("push", revision))
            return published

        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "deployment_plan", return_value=jobs),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy, "confirm", return_value=True),
            patch.object(deploy, "publish", side_effect=push),
            patch.object(deploy, "apply_job",
                         side_effect=lambda name, desired, revision, *_: events.append((name, revision))),
        ):
            self.assertEqual(deploy.deploy(None, self.cache_file, {}), 0)
        self.assertEqual(events, [("github-keys", REVISION), ("push", REVISION), ("nas", published),
                                  ("github-keys-remove-extra", published)])

    def test_actual_remote_revision_recorded_and_other_hosts_still_attempted(self):
        self.enterContext(patch.object(deploy, "prepare_publish"))
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish", return_value=REVISION),
            patch.object(deploy, "live_status", return_value=("pending", "old")),
            patch.object(deploy, "deploy_host",
                         side_effect=(REVISION, "b" * 40, deploy.DeployError("failed"))),
        ):
            self.assertEqual(deploy.deploy("hosts", self.cache_file, {}, yes=True), 1)
        saved = deploy.load_cache(self.cache_file)
        self.assertEqual(saved["nas"]["inputs"], {"revision": "b" * 40})
        self.assertNotIn("deployed_at", saved["quicksilver"])

    def test_failed_extra_preserves_cache(self):
        def fail():
            raise deploy.DeployError("upload failed")

        job = deploy.Job("recovery", {"keys": "old"}, fail)
        cache = {}
        deploy.record(self.cache_file, cache, job, REVISION, "last ISO")
        before = self.cache_file.read_bytes()
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "extra_job", return_value=job),
        ):
            self.assertEqual(deploy.deploy("recovery", self.cache_file, cache), 1)
        self.assertEqual(self.cache_file.read_bytes(), before)

    def test_public_key_fingerprint_ignores_order_and_comments(self):
        kind = b"ssh-ed25519"
        prefix = len(kind).to_bytes(4, "big") + kind
        keys = [f"ssh-ed25519 {deploy.base64.b64encode(prefix + blob).decode()}"
                for blob in (b"example-1", b"example-2")]
        first = json.dumps([key + " original comment" for key in keys])
        second = json.dumps([key + " different comment" for key in reversed(keys)])
        with patch.object(deploy, "output", side_effect=(first, second)):
            original, changed = deploy.public_keys(), deploy.public_keys()
        self.assertEqual(original, dict.fromkeys(keys, "original comment"))
        self.assertEqual(changed, dict.fromkeys(keys, "different comment"))
        self.assertEqual(deploy.key_fingerprint(original), deploy.key_fingerprint(changed))
        self.assertEqual(deploy.key_fingerprint(original),
                         deploy.sha256("".join(f"{key}\n" for key in sorted(keys)).encode()))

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
            self.assertEqual(env["GH_CONFIG_DIR"], str(directory))
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertTrue(all(name not in env for name in deploy.GITHUB_SESSION_UNSET))
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

        def login(*args, cwd, env):
            check_isolation(cwd, env)
            self.assertIn("present         missing  SHA256:p5N7ZLjKpY8Dchu2us9ceMsjX+vg5wsbhM2ZVBRhoI4",
                          stdout.getvalue())
            self.assertIn("missing         present  SHA256:FjZ6rLZ6SgF8jairlWgsyzkIY3gPcRTdoKDgxVZEx8Q",
                          stdout.getvalue())
            self.assertEqual(args[:3], ("gh", "auth", "login"))
            self.assertIn("--skip-ssh-key", args)
            self.assertIn("--insecure-storage", args)
            self.assertEqual(args[-2:], ("--scopes", "admin:public_key,admin:ssh_signing_key"))
            (directory / "hosts.yml").write_text("temporary credential")
            events.append("login")

        def gh(*args, cwd, env, **kwargs):
            check_isolation(cwd, env)
            if args == ("gh", "auth", "logout", "--help"):
                return SimpleNamespace(stdout="--no-revoke")
            if args == ("gh", "auth", "logout", "--hostname", "github.com"):
                self.assertTrue((directory / "hosts.yml").exists())
                events.append("revoke")
                return SimpleNamespace(stderr="Revoked GitHub CLI OAuth token for ilma4")
            self.assertEqual(args[:4], ("gh", "api", "--hostname", "github.com"))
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
            patch.object(deploy, "public_keys", return_value=keys) as public_keys,
            patch.object(deploy, "github_public_key_pages", side_effect=registrations.__getitem__),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.dict(os.environ, {"GH_CONFIG_DIR": "/normal", "GH_TOKEN": "normal-token"}),
            patch.object(deploy, "run", side_effect=login),
            patch.object(deploy, "probe", side_effect=gh),
            patch.object(deploy.shutil, "which", return_value="/bin/gh"),
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish") as publish,
            patch.object(deploy, "confirm", return_value=False) as confirm,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            job = deploy.target_job("github-keys", REVISION)
            self.assertEqual(job.desired["destination"], "ilma4@github.com")
            self.assertEqual(deploy.live_status(job, {}), (
                "pending", "missing registrations: 1 authentication, 1 signing"
            ))
            cache = {}
            self.assertIn("github-keys", deploy.KEY_JOBS)
            self.assertEqual(deploy.deploy("github-keys", self.cache_file, cache), 0)
            with patch.object(deploy.shutil, "which", side_effect=AssertionError("gh not needed")):
                self.assertEqual(deploy.deploy("github-keys", self.cache_file, cache), 0)
            self.assertEqual(deploy.live_status(job, {}), ("deployed", ""))
            cleanup = deploy.target_job("github-keys-remove-extra", REVISION)
            self.assertEqual(deploy.live_status(cleanup, {}), (
                "pending", "1 extra registration(s) available for review"
            ))
            self.assertIn("extra           -", stdout.getvalue())
            self.assertIn(f"present         missing  {deploy.key_label(first)}  'configured workstation'",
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
        with self.assertRaisesRegex(deploy.DeployError, "expected 'ilma4'"):
            deploy.upload_github_keys({"ssh-ed25519 first": ""}, api)
        api.assert_called_once_with("/user", "--jq", ".login")

    def test_github_key_upload_checks_both_lists_before_writing(self):
        api = Mock(side_effect=(
            "ilma4\n", "[[]]", deploy.DeployError("signing key permissions missing")
        ))
        with self.assertRaisesRegex(deploy.DeployError, "signing key permissions missing"):
            deploy.upload_github_keys({"ssh-ed25519 first": ""}, api)
        self.assertEqual(len(api.call_args_list), 3)
        self.assertEqual(api.call_args.args, ("/user/ssh_signing_keys", "--paginate", "--slurp"))

    def test_github_removes_only_the_approved_registration_with_unchanged_id(self):
        desired = device_key(b"d")
        extra = device_key(b"e")
        api = Mock(side_effect=(
            "ilma4\n", json.dumps([[{"key": desired}, {"key": extra, "id": 7}]]),
            json.dumps([[{"key": desired}, {"key": extra, "id": 8}]]), ""
        ))
        result = deploy.remove_github_keys(
            {desired: ""}, api, [("authentication", extra, 5), ("signing", extra, 8)],
        )
        self.assertEqual(len(api.call_args_list), 4)
        api.assert_called_with("/user/ssh_signing_keys/8", "--method", "DELETE", "--silent")
        self.assertIn("removed 1, kept 1 extra", result)

    def test_github_cleanup_refuses_to_delete_when_configured_registrations_are_missing(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        api = Mock(side_effect=("ilma4\n", json.dumps([[{"key": extra, "id": 7}]]), "[[]]"))
        with self.assertRaisesRegex(deploy.DeployError, "Could not verify the configured GitHub keys"):
            deploy.remove_github_keys({desired: ""}, api, [("authentication", extra, 7)])
        self.assertEqual(api.call_count, 3)

    def test_github_extra_only_prompts_individually_before_one_time_login(self):
        desired, extra = device_key(b"d"), device_key(b"e")
        directory = self.home / "github-auth"
        def login(*args, **kwargs):
            self.assertEqual(confirm.call_count, 2)
            (directory / "hosts.yml").write_text("temporary credential")

        with (
            patch.object(deploy, "github_registered_keys", return_value={
                "authentication": {desired: deploy.GitHubKey(1), extra: deploy.GitHubKey(7)},
                "signing": {desired: deploy.GitHubKey(2), extra: deploy.GitHubKey(8)},
            }),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy.shutil, "which", return_value="/bin/gh"),
            patch.object(deploy, "confirm", side_effect=(False, True)) as confirm,
            patch.object(deploy, "run", side_effect=login),
            patch.object(deploy, "remove_github_keys") as remove,
            patch.object(deploy, "probe", side_effect=(
                SimpleNamespace(stdout="--no-revoke"),
                SimpleNamespace(stderr="Revoked GitHub CLI OAuth token"),
            )),
        ):
            deploy.deploy_github_keys({desired: ""}, remove_extra=True)
        self.assertIn("authentication", confirm.call_args_list[0].args[0])
        self.assertIn("signing", confirm.call_args_list[1].args[0])
        self.assertEqual(remove.call_args.args[2], [("signing", extra, 8)])

    def test_github_temporary_credentials_are_revoked_if_upload_fails_or_is_interrupted(self):
        directory = self.home / "github-auth"

        def login(*_args, **_kwargs):
            (directory / "hosts.yml").write_text("temporary credential")

        for error in (deploy.DeployError("upload failed"), KeyboardInterrupt()):
            with (
                self.subTest(error=type(error)),
                patch.object(deploy, "github_public_key_pages", return_value=[[]]),
                patch.object(deploy, "cache_file", return_value=self.cache_file),
                patch.object(deploy.sys.stdin, "isatty", return_value=True),
                patch.object(deploy.shutil, "which", return_value="/bin/gh"),
                patch.object(deploy, "run", side_effect=login),
                patch.object(deploy, "upload_github_keys", side_effect=error),
                patch.object(deploy, "probe", side_effect=(
                    SimpleNamespace(stdout="--no-revoke"),
                    SimpleNamespace(stderr="Revoked GitHub CLI OAuth token"),
                )) as probe,
            ):
                with self.assertRaises(type(error)):
                    deploy.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
                self.assertEqual(probe.call_args.args, ("gh", "auth", "logout", "--hostname", "github.com"))
                self.assertFalse(directory.exists())

    def test_github_failed_revocation_keeps_isolated_credentials_for_retry(self):
        directory = self.home / "github-auth"

        def login(*_args, **_kwargs):
            (directory / "hosts.yml").write_text("temporary credential")

        with (
            patch.object(deploy, "github_public_key_pages", return_value=[[]]),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy.shutil, "which", return_value="/bin/gh"),
            patch.object(deploy, "run", side_effect=login) as run,
            patch.object(deploy, "upload_github_keys"),
            patch.object(deploy, "probe", side_effect=(
                SimpleNamespace(stdout="--no-revoke"), deploy.DeployError("network error")
            )),
        ):
            for _ in range(2):
                with self.assertRaisesRegex(deploy.DeployError, "Temporary GitHub login may still be active"):
                    deploy.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
            run.assert_called_once()
            self.assertTrue((directory / "hosts.yml").exists())

    def test_github_does_not_log_in_with_a_cli_that_only_removes_local_credentials(self):
        with (
            patch.object(deploy, "github_public_key_pages", return_value=[[]]),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy.shutil, "which", return_value="/bin/gh"),
            patch.object(deploy, "probe", return_value=SimpleNamespace(stdout="Logout locally")),
            patch.object(deploy, "run") as run,
        ):
            with self.assertRaisesRegex(deploy.DeployError, "Upgrade gh"):
                deploy.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
        run.assert_not_called()
        self.assertFalse((self.home / "github-auth").exists())

    def test_github_does_not_log_in_when_public_status_is_unavailable(self):
        with (
            patch.object(deploy, "github_public_key_pages", side_effect=OSError("check failed")),
            patch.object(deploy, "cache_file", return_value=self.cache_file),
            patch.object(deploy, "run") as run,
            patch.object(deploy, "probe") as probe,
        ):
            with self.assertRaisesRegex(OSError, "check failed"):
                deploy.deploy_github_keys({"ssh-ed25519 Zmlyc3Q=": ""})
        run.assert_not_called()
        probe.assert_not_called()
        self.assertFalse((self.home / "github-auth").exists())

    def test_tailscale_status_tracks_config_but_not_state(self):
        project = self.home / "infra" / "tailscale"
        project.mkdir(parents=True)
        state = project / "terraform.tfstate"
        config = project / "policy.hujson"
        config.write_text("{}")
        with patch.object(deploy, "ROOT", self.home):
            before = deploy.tailscale_fingerprint()
            state.write_text("changed state")
            self.assertEqual(deploy.tailscale_fingerprint(), before)
            config.write_text('{"ssh":[]}')
            self.assertNotEqual(deploy.tailscale_fingerprint(), before)

    def test_preflight_reuses_pending_tailscale_check_without_probing_it(self):
        job = deploy.Job("tailscale", {"config": "new"})
        other = deploy.Job("bc250-keys", {"keys": "desired"})
        names = (job.name, other.name)
        observation = deploy.record_observation(self.cache_file, {}, job, "pending", "Terraform plan has changes")
        cache = deploy.load_cache(self.cache_file)
        with (
            patch.object(deploy, "target_job", side_effect=lambda name, _: job if name == job.name else other),
            patch.object(deploy, "live_status", return_value=("deployed", "")) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.deployment_plan(names, REVISION, self.cache_file, cache, []), [job])
            live.assert_called_once_with(other, {})
            self.assertIn(f"tailscale: pending (cached, {observation['checked_at']})", stdout.getvalue())
            self.assertEqual(deploy.load_cache(self.cache_file)[job.name]["observation"], observation)

            self.assertEqual(deploy.deployment_plan(names, REVISION, self.cache_file, cache, [], refresh=True), [])
            self.assertEqual([call.args[0] for call in live.call_args_list], [other, job, other])
            self.assertEqual(deploy.load_cache(self.cache_file)[job.name]["observation"]["state"], "deployed")

    def test_preflight_refreshes_missing_expired_or_invalid_tailscale_checks(self):
        name = "tailscale"
        job = deploy.Job(name, {"config": "current"})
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
                patch.object(deploy, "datetime", wraps=datetime) as clock,
                patch.object(deploy, "target_job", return_value=job),
                patch.object(deploy, "live_status", return_value=("deployed", "")) as live,
            ):
                clock.now.return_value = now
                self.cache_file.unlink(missing_ok=True)
                cache = {}
                if checked_at is not None:
                    check = dict(checked_at=checked_at, state=state, inputs=inputs, detail="")
                    deploy.save_entry(self.cache_file, cache, name, {"observation": check})
                self.assertEqual(deploy.deployment_plan((name,), REVISION, self.cache_file, cache, []), [])
                live.assert_called_once()
                saved = deploy.load_cache(self.cache_file)[name]["observation"]
                self.assertEqual((saved["checked_at"], saved["inputs"], saved["state"]),
                                 (now.isoformat(), job.desired, "deployed"))

    def test_fresh_tailscale_apply_is_reused_but_status_refresh_still_checks(self):
        job = deploy.Job("tailscale", {"config": "current"})
        cache = {}
        applied_at = (datetime.now(timezone.utc) - timedelta(days=29)).isoformat()
        with patch.object(deploy, "timestamp", return_value=applied_at):
            deploy.record(self.cache_file, cache, job, REVISION)
        with (
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", (job.name,)),
            patch.object(deploy, "target_job", return_value=job),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "live_status", return_value=("deployed", "")) as live,
        ):
            self.assertEqual(deploy.deployment_plan((job.name,), REVISION, self.cache_file, cache, []), [])
            self.assertEqual(deploy.show_status(self.cache_file, cache), 0)
            live.assert_not_called()
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 0)
            live.assert_called_once()

    def test_refresh_persists_live_results_without_rewriting_deployment_history(self):
        name = "bc250-keys"
        job = deploy.Job(name, {"keys": "desired"}, lambda: self.fail("status tried to deploy"))
        cache = {}
        deploy.record(self.cache_file, cache, job, REVISION)
        deployment = cache[name].copy()
        with (
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", (name,)),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "extra_job", return_value=job),
            patch.object(deploy, "live_status", return_value=("pending", "1 main key missing")) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 0)
            saved = deploy.load_cache(self.cache_file)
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
        self.assertEqual(deploy.offer_reason(job, cache[name]), "1 main key missing")

    def test_refresh_reports_key_details_in_job_output_not_the_summary_or_cache(self):
        first, second, third, fourth = (device_key(byte) for byte in (b"a", b"b", b"c", b"d"))
        keys = {first: "workstation", second: "laptop", third: "new key"}
        auth = {first: deploy.GitHubKey(1, "registered workstation"),
                fourth: deploy.GitHubKey(4, "retired key")}
        signing = {key: deploy.GitHubKey(None) for key in keys}
        options = 'from="192.0.2.0/24"'
        with (
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", ("bc250-keys", "bc250-keys-remove-extra", "hetzner-keys",
                                           deploy.GITHUB_KEY_JOB, "github-keys-remove-extra")),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "public_keys", return_value=keys),
            patch.object(deploy, "live_authorized_keys", side_effect=lambda name: (
                f"{first} remote comment\n{options} {second}\n{fourth} old key\ninvalid line\n"
                if name == "bc250-keys" else "\n".join(keys)
            )) as authorized,
            patch.object(deploy, "github_registered_keys", return_value={
                "authentication": auth, "signing": signing,
            }) as registered,
            patch.object(deploy, "confirm") as confirm,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, refresh=True), 0)
        logs, summary = stdout.getvalue().split("Live status summary:")
        self.assertIn(f"present: {deploy.key_label(first)}  'remote comment'", logs)
        self.assertIn(f"missing unrestricted entry: {deploy.key_label(second)}  'laptop'", logs)
        self.assertIn(f"restricted: {deploy.key_label(second)}  'laptop'  (options: {options!r})", logs)
        self.assertIn(f"missing: {deploy.key_label(third)}  'new key'", logs)
        self.assertIn(f"extra: {deploy.key_label(fourth)}  'old key'", logs)
        self.assertIn("1 unrecognized line(s)", logs)
        self.assertNotIn(f"SSH keys on {deploy.HETZNER}:", logs)
        self.assertIn("Authentication  Signing  Key", logs)
        self.assertIn(f"missing         present  {deploy.key_label(second)}  'laptop'", logs)
        self.assertIn(f"extra           -        {deploy.key_label(fourth)}  'retired key'", logs)
        self.assertIn("'registered workstation'", logs)
        self.assertRegex(summary, r"bc250:\n  deploy keys .*2 main key\(s\) missing\n"
                                  r"  remove extra .*1 extra key\(s\) available for review")
        self.assertRegex(summary, r"github:\n  deploy keys .*missing registrations: 2 authentication\n"
                                  r"  remove extra .*1 extra registration\(s\) available for review")
        self.assertNotIn("SHA256:", summary)
        self.assertNotIn("SHA256:", self.cache_file.read_text())
        self.assertEqual(authorized.call_count, 3)
        self.assertEqual(registered.call_count, 2)
        confirm.assert_not_called()

    def test_inventory_runs_read_only_and_is_listed_in_status_and_deploy_results(self):
        name = f"{deploy.LOCAL}-zed"
        with (
            patch.object(deploy, "audit_targets", return_value=(name,)),
            patch.object(deploy, "local_output", return_value="msi-modern"),
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", ()),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "audit_settings", return_value={"home": str(self.home)}),
            patch.object(deploy, "audit_probe", return_value=json.dumps(
                [str(self.home), {"Extensions": ["extra-extension"]}]
            )),
            patch.object(deploy, "confirm") as confirm,
            patch.object(deploy, "prepare_publish") as publish,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.show_status(self.cache_file, {}, refresh=True, audit="zed"), 0)
            self.assertIn("Extensions: extra-extension", stdout.getvalue().split("Live status summary:")[1])
            self.assertEqual(deploy.deploy("deploy", self.cache_file, {}), 0)
            self.assertIn("Extensions: extra-extension", stdout.getvalue().split("Deployment summary:")[1])
        confirm.assert_not_called()
        publish.assert_not_called()
        self.assertNotIn("deployed_at", deploy.load_cache(self.cache_file)[name])

    def test_inventory_does_not_connect_to_disabled_profiles(self):
        with patch.object(deploy, "audit_settings", return_value=None), patch.object(deploy, "audit_probe") as probe:
            self.assertEqual(deploy.live_audit("nas-zed", REVISION), ("reported", "zed is not enabled for ilma4"))
        probe.assert_not_called()

    def test_android_pi_audit_never_starts_lima_vm(self):
        args = ("android-vm", "ilma4", "/home/ilma4.guest", "pi", {})
        with (
            patch.object(deploy.platform, "system", return_value="Darwin"),
            patch.object(deploy.shutil, "which", return_value="/somewhere/limactl"),
            patch.object(deploy, "probe", side_effect=[SimpleNamespace(stdout="Stopped")]) as probe,
        ):
            with self.assertRaisesRegex(deploy.TargetUnavailable, "not running"):
                deploy.audit_probe(*args)
            self.assertEqual(probe.call_args.args[:2], ("limactl", "list"))
            probe.assert_called_once()
            probe.side_effect = [SimpleNamespace(stdout="Running"), SimpleNamespace(stdout="[]")]
            self.assertEqual(deploy.audit_probe(*args), "[]")
            self.assertEqual(probe.call_args.args[:3], ("limactl", "shell", "--start=false"))

    def test_refresh_can_cache_a_target_without_a_deployment_record(self):
        job = deploy.Job("hetzner-keys", {"keys": "desired"}, lambda: None)
        cache = {}
        deploy.record_observation(self.cache_file, cache, job, "deployed", "")
        saved = deploy.load_cache(self.cache_file)[job.name]
        self.assertNotIn("deployed_at", saved)
        self.assertIsNone(deploy.offer_reason(job, saved))
        changed = deploy.Job(job.name, {"keys": "changed"}, job.deploy)
        self.assertIsNone(deploy.matching_observation(changed, saved))
        self.assertEqual(deploy.offer_reason(changed, saved), "unrecorded")
        deploy.record(self.cache_file, cache, changed, REVISION)
        self.assertNotIn("observation", deploy.load_cache(self.cache_file)[job.name])

    def test_refresh_caches_unclassified_probe_error_as_unknown(self):
        name = "bc250-keys"
        job = deploy.Job(name, {"keys": "desired"}, lambda: None)
        cache = {}
        deploy.record_observation(self.cache_file, cache, job, "deployed", "")
        with (
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", (name,)),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "extra_job", return_value=job),
            patch.object(deploy, "live_status", side_effect=deploy.DeployError("invalid response")),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 1)
        self.assertEqual(deploy.load_cache(self.cache_file)[name]["observation"]["state"], "unknown")

    def test_cached_and_live_summaries_share_colors(self):
        names = ("nas", "bc250", "quicksilver", "recovery")
        cache = {}
        with (
            patch.object(deploy, "HOSTS", names),
            patch.object(deploy, "EXTRAS", ()),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "target_job", side_effect=lambda name, rev: deploy.Job(name, {}, lambda: None)),
            patch.object(deploy, "live_status", side_effect=[
                ("deployed", "up to date"), ("pending", "files differ"),
                deploy.TargetUnavailable("Connection refused"), deploy.DeployError("invalid response"),
            ]) as live,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
            patch.object(stdout, "isatty", return_value=True) as tty,
            patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": ""}),
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 1)
            rows = stdout.getvalue().split("Live status summary:\n", 1)[1]
            self.assertRegex(rows, r"bc250:\n  config +[^\n]*\n  recovery +[^\n]*\nquicksilver ")
            for code, state in (("32", "deployed"), ("33", "pending"), ("38;5;208", "unavailable"), ("31", "unknown")):
                self.assertIn(f"\x1b[{code}m{state}", rows)
            saved = deploy.load_cache(self.cache_file)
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
            (("ssh", "test"), 255, "ssh: connect to host test port 22: Connection refused", deploy.TargetUnavailable),
            (("sftp", "test"), 1, "ssh: Could not resolve hostname test\nConnection closed", deploy.TargetUnavailable),
            (("ssh", "test"), 1, "build failed: Connection refused", deploy.DeployError),
            (("terraform", "plan"), 255, "Connection refused", deploy.DeployError),
        ):
            with self.subTest(args=args, code=code), patch.object(
                deploy.subprocess, "run", return_value=SimpleNamespace(returncode=code, stderr=stderr)
            ):
                with self.assertRaises(expected) as ctx:
                    deploy.probe(*args)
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
            self.assertEqual(deploy.quicksilver_revision(), REVISION)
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
            with self.assertRaisesRegex(deploy.TargetUnavailable, "Tailscale SSH login required") as error:
                deploy.quicksilver_revision()
        self.assertNotIn(url, str(error.exception))
        self.assertEqual(stderr.getvalue(), "")

    def test_deploy_worker_reports_unavailable_ssh(self):
        deps = {"nas": []}
        with patch.object(deploy, "apply_job", side_effect=subprocess.CalledProcessError(255, ("ssh", "nas"))):
            states = deploy.run_workers(self.home / "plan.json", self.cache_file, REVISION, deps, [],
                                        operation="deploy", specs={"nas": [{}, None]})
        self.assertEqual(states, {"nas": "unavailable"})

    def test_live_keys_does_not_count_commented_or_restricted_keys(self):
        job = deploy.Job("bc250-keys", {"destination": deploy.BC250}, lambda: None)
        first, second = device_key(b"a"), device_key(b"b")
        with (
            patch.object(deploy, "public_keys", return_value={first: "", second: ""}),
            patch.object(deploy, "live_authorized_keys", return_value=(
                f"# {second}\n" f'from="192.0.2.0/24" {second}\n'
                f"{first} some comment\n"
            )),
        ):
            self.assertEqual(deploy.live_status(job, None), ("pending", "1 main key(s) missing"))

    def test_device_report_shows_comments_for_missing_and_existing_keys(self):
        first, second, third = (device_key(byte) for byte in (b"a", b"b", b"c"))
        with (
            patch.object(deploy, "live_authorized_keys", return_value=f"{second}\n{third} remote comment\n"),
            patch.object(deploy, "run") as run,
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            deploy.deploy_keys("bc250-keys", "bc250", None, {
                first: "missing workstation key", second: "configured comment", third: "another comment",
            })
        self.assertIn(f"missing: {deploy.key_label(first)}  'missing workstation key'", stdout.getvalue())
        self.assertIn(f"present: {deploy.key_label(second)}  'configured comment'", stdout.getvalue())
        self.assertIn(f"present: {deploy.key_label(third)}  'remote comment'", stdout.getvalue())
        self.assertEqual(run.call_args.kwargs["input"], f"{first}\n")

    def test_keenetic_uses_verified_endpoint_for_install_and_refresh(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(deploy, "public_keys", return_value={device_key(b"a"): ""}),
            patch.object(deploy, "run") as run,
            patch.object(deploy, "probe", return_value=SimpleNamespace(stdout=b"")) as probe,
        ):
            job = deploy.extra_job("keenetic-keys", REVISION)
            job.deploy()
            deploy.live_authorized_keys("keenetic-keys")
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
            (bin_dir / tool).symlink_to(deploy.shutil.which(tool))
        before = "# café\r\nkeep\r\nremove"
        after = "# café\r\nkeep\r\n"
        authorized_keys.write_bytes(before.encode())

        with (
            patch.dict(os.environ, HOME=str(self.home), PATH=str(bin_dir)),
            patch.object(deploy, "PROBE_SSH", (str(bin_dir / "sh"), "-c")),
            patch.object(deploy, "ssh_target", return_value=()),
        ):
            expected = deploy.live_authorized_keys("keenetic-keys")
            self.assertEqual(expected, before)
            for unchanged in (False, True):
                current = before if unchanged else before + "\n"
                authorized_keys.write_bytes(current.encode())
                if unchanged:
                    deploy.replace_authorized_keys("keenetic-keys", deploy.KEENETIC, "2222", expected, after)
                    self.assertEqual(authorized_keys.read_bytes(), after.encode())
                    self.assertEqual(authorized_keys.stat().st_mode & 0o777, 0o600)
                else:
                    with self.assertRaisesRegex(deploy.DeployError, "changed since review"):
                        deploy.replace_authorized_keys("keenetic-keys", deploy.KEENETIC, "2222", expected, after)
                    self.assertEqual(authorized_keys.read_bytes(), current.encode())
                self.assertEqual(list(ssh_dir.iterdir()), [authorized_keys])

    def test_device_removal_is_per_entry_and_shows_ssh_options_even_with_yes(self):
        desired, extra, restricted = (device_key(byte) for byte in (b"d", b"e", b"r"))
        with_options = f'command="wrapper \\"arg with spaces\\"",no-pty {restricted} cron backup\n'
        before = f"# keep comment\n{desired}\n{extra} keep this\n{with_options}"
        for name in ("bc250-keys", "keenetic-keys", "hetzner-keys"):
            with (
                self.subTest(name=name),
                patch.object(deploy, "public_keys", return_value={desired: ""}),
                patch.object(deploy, "live_authorized_keys", return_value=before),
                patch.object(deploy, "clean_revision", return_value=REVISION),
                patch.object(deploy, "confirm", side_effect=(False, True)) as confirm,
                patch.object(deploy, "replace_authorized_keys") as replace,
                patch.object(deploy, "run") as run,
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
            patch.object(deploy, "storage_sftp") as sftp,
            patch.object(deploy, "live_authorized_keys", return_value="changed"),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "changed since review"):
                deploy.replace_authorized_keys("hetzner-keys", deploy.HETZNER, "23", "before", "after")
        self.assertEqual(sftp.call_count, 2)
        self.assertTrue(sftp.call_args_list[0].args[2].startswith("put "))
        self.assertTrue(sftp.call_args_list[1].args[2].startswith("-rm "))

    def test_live_local_requires_matching_active_generation_if_revision_is_null(self):
        job = deploy.Job(deploy.LOCAL, {"revision": REVISION}, lambda: None)
        entry = {"generation": "/nix/store/deployed", "inputs": job.desired}
        with patch.object(deploy, "probe", return_value=SimpleNamespace(stdout="null\n")):
            with patch.object(deploy, "current_generation", return_value="/nix/store/deployed"):
                self.assertEqual(deploy.live_status(job, entry)[0], "deployed")
            with patch.object(deploy, "current_generation", return_value="/nix/store/other"):
                with self.assertRaises(deploy.DeployError):
                    deploy.live_status(job, entry)

    def test_live_tailscale_plan_exit_two_means_pending(self):
        job = deploy.Job("tailscale", {}, lambda: None)
        with (
            patch.object(deploy, "terraform_command", return_value=("terraform-wrapper", "status")),
            patch.object(deploy, "probe", return_value=SimpleNamespace(returncode=2)) as probe,
        ):
            self.assertEqual(deploy.live_status(job, None), ("pending", "Terraform plan has changes"))
        self.assertEqual(probe.call_args.args, ("terraform-wrapper", "status"))
        self.assertEqual(probe.call_args.kwargs["ok"], (0, 2))

    def test_interactive_tailscale_status_keeps_terminal_for_sudo(self):
        job = deploy.Job("tailscale", {}, lambda: None)
        for interactive in (True, False):
            with (
                patch.object(sys.stdin, "isatty", return_value=interactive),
                patch.object(deploy, "terraform_command", return_value=("terraform-wrapper", "status")),
                patch.object(deploy, "probe", return_value=SimpleNamespace(returncode=0)) as probe,
            ):
                self.assertEqual(deploy.live_status(job, None)[0], "deployed")
            self.assertEqual(probe.call_args.kwargs["detached"], not interactive)

    def test_tailscale_uses_tools_on_path_without_invoking_nix(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(deploy.shutil, "which", side_effect=lambda tool: f"/bin/{tool}"),
        ):
            for action in ("status", "deploy"):
                self.assertEqual(deploy.terraform_command(action),
                                 ("./infra/tailscale/terraform.sh", action))

    def test_missing_terraform_tools_suggests_loading_the_shell(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(deploy.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "Run nix develop or reload direnv"):
                deploy.terraform_command("status")

    def test_live_recovery_checks_release_keys_and_boot_files(self):
        first, second = device_key(b"a"), device_key(b"b")
        job = deploy.Job("recovery", {"release": "26.11", "keys": deploy.key_fingerprint([first])},
                         lambda: None)
        with (
            patch.object(deploy, "public_keys", return_value={first: "new key"}),
            patch.object(deploy, "probe", return_value=SimpleNamespace(
                stdout=f"26.05.old\nmismatch\n{second} old key\n"
            )),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.live_status(job, None), (
                "pending", "26.05.old; want 26.11; SSH keys differ; boot entry or files differ"
            ))
            self.assertIn(f"missing: {deploy.key_label(first)}  'new key'", stdout.getvalue())
            self.assertIn(f"extra: {deploy.key_label(second)}  'old key'", stdout.getvalue())
        with (
            patch.object(deploy, "probe", return_value=SimpleNamespace(stdout=f"26.11.current\nmatch\n{first}\n")),
            patch.object(sys, "stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(deploy.live_status(job, None), ("deployed", "26.11.current"))
            self.assertEqual(stdout.getvalue(), "")

    def test_explicit_recovery_records_baseline_without_publishing_hosts(self):
        job = deploy.Job("recovery", {"release": "26.11", "keys": "new"}, lambda: "bc250:ISO")
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "extra_job", return_value=job),
            patch.object(deploy, "publish") as publish,
        ):
            self.assertEqual(deploy.deploy("recovery", self.cache_file, {}), 0)
        publish.assert_not_called()
        entry = deploy.load_cache(self.cache_file)["recovery"]
        self.assertEqual(entry["detail"], "bc250:ISO")
        self.assertFalse(deploy.offer_reason(job, entry))

    def run_receiver(self, script, *args, data):
        return subprocess.run(("sh", "-c", script, "sh", *args), input=data,
                              env=dict(os.environ, HOME=str(self.home)), capture_output=True)

    def test_linux_key_install_is_additive_and_idempotent(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        file.write_text("ssh-ed25519 old without a newline")
        for _ in range(2):
            # The Keenetic shell does not supply mktemp.
            result = self.run_receiver("mktemp() { exit 99; }\n" + deploy.ADD_KEYS,
                                       data=b"ssh-ed25519 new\n")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(file.read_text(), "ssh-ed25519 old without a newline\nssh-ed25519 new\n")
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_linux_key_install_does_not_override_restrictions(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        previous = 'command="restricted command" ssh-ed25519 limited\n'
        file.write_text(previous)
        result = self.run_receiver(deploy.ADD_KEYS, data=b"ssh-ed25519 new\nssh-ed25519 limited\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(file.read_text(), previous)

    def test_remote_key_replacement_refuses_truncated_input(self):
        file = self.home / ".ssh" / "authorized_keys"
        file.parent.mkdir()
        previous = b"original keys\n"
        file.write_bytes(previous)
        receiver = ("stage=.stage\n" f"expected_size={len(previous)}\n" "replacement_size=9\n"
                    + deploy.REPLACE_AUTHORIZED_KEYS)
        result = self.run_receiver(receiver, data=previous + b"approved")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Incomplete authorized_keys replacement", result.stderr)
        self.assertEqual(file.read_bytes(), previous)
        self.assertFalse((file.parent / ".stage").exists())

    def test_recovery_upload_passes_size_checksum_and_raw_iso_to_receiver(self):
        data = b"example ISO data\x00\xff"
        image = self.home / "recovery.iso"
        image.write_bytes(data)

        def ssh(*args, stdin):
            self.assertEqual(args[-2], deploy.BC250)
            self.assertTrue(args[-1].endswith(f"deploy-recovery-bc250 {deploy.sha256(data)} {len(data)}"))
            self.assertEqual(stdin.read(), data)

        with (
            patch.object(deploy, "build_iso", return_value=image) as build,
            patch.object(deploy, "check_revision"),
            patch.object(deploy, "run", side_effect=ssh) as call,
        ):
            result = deploy.deploy_recovery(REVISION)
        self.assertEqual(build.call_args.args[1], REVISION)
        call.assert_called_once()
        self.assertIn("/dev/nvme0n1p3", result)

    def test_macos_recovery_build_sends_the_git_flakes_derivation(self):
        flake = f"git+{self.home.as_uri()}?ref=HEAD"
        drv = "/nix/store/example-recovery.iso.drv"
        tmp = "/tmp/i4-recovery.ABC123"
        image = self.home / "recovery.iso"
        image.touch()
        with (
            patch.object(deploy, "flake_ref", return_value=deploy.nullcontext(flake)) as flake_ref,
            patch.object(deploy.platform, "system", return_value="Darwin"),
            patch.object(deploy, "output", side_effect=(drv, tmp)) as output,
            patch.object(deploy, "run") as run,
        ):
            self.assertEqual(deploy.build_iso(self.home, REVISION), image)
        flake_ref.assert_called_once_with(REVISION)
        self.assertEqual(output.call_args_list[0].args, (
            "nix", "eval", "--no-update-lock-file", "--raw", f"{flake}#{deploy.ISO_OUTPUT}.drvPath",
        ))
        self.assertEqual(run.call_args_list[0].args, ("nix", "copy", "--to", f"ssh://{deploy.BUILDER}", drv))
        self.assertEqual(shlex.split(run.call_args_list[1].args[-1])[:3], ["nix", "build", f"{drv}^out"])

    def test_recovery_receiver_requires_matching_live_identity(self):
        receiver = deploy.ROOT / "utils" / "deploy-recovery-bc250.sh"
        script = r"""
set -euo pipefail
source "$1"
identity_mount=$2
findmnt() { printf '%s\n' "$MOUNT_INFO"; }
matches_recovery_identity "$identity_mount/entry"
"""
        key = self.home / "ssh_host_ecdsa_key"
        subprocess.run(("ssh-keygen", "-qt", "ecdsa", "-b", "384", "-N", "", "-f", str(key)), check=True)
        pin = deploy.sha256(" ".join(key.with_suffix(".pub").read_text().split()[:2]).encode())
        for mount_info, marker, valid in (
            ("ext4 ro,nosuid,nodev,norecovery", f"i4.bc250-recovery-ssh={pin}", True),
            ("ext4 ro,nosuid,nodev,norecovery", "", False),
            ("ext4 ro,nosuid,nodev,norecovery", f"i4.bc250-recovery-ssh={'0' * 64}", False),
            ("ext4 rw,nosuid,nodev", f"i4.bc250-recovery-ssh={pin}", False),
        ):
            with self.subTest(mount_info=mount_info, marker=marker):
                (self.home / "entry").write_text(f"options init=/nix/store/test-system/init root=fstab {marker}\n")
                result = subprocess.run(
                    ("bash", "-c", script, "--", str(receiver), str(self.home)),
                    env=dict(os.environ, MOUNT_INFO=mount_info), capture_output=True, text=True,
                )
                self.assertEqual(result.returncode == 0, valid, result.stderr)

    def test_recovery_receiver_uses_matching_kernel_initrd_and_boot_options(self):
        receiver = deploy.ROOT / "utils" / "deploy-recovery-bc250.sh"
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


class BC250ReceiverTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("bc250_receive", deploy.ROOT / "hosts/bc250/receive.py")
        self.receiver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.receiver)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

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
