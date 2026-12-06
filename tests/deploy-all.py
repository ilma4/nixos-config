#!/usr/bin/env python3

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace


spec = importlib.util.spec_from_file_location(
    "deploy_all", Path(__file__).resolve().parents[1] / "utils" / "deploy-all.py"
)
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)

REVISION = "a" * 40


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.cache_file = self.home / "status.json"

    def test_publish_uses_commit_id_rewritten_by_sign_on_push(self):
        signed = "b" * 40
        # No upstream changes; signing rewrote the ID but not the change or its tree.
        with (
            patch.object(deploy, "clean_revision", side_effect=(REVISION, REVISION, signed)),
            patch.object(deploy, "jj", side_effect=("", "same-change", "same-change", "")),
            patch.object(deploy, "revision_at", return_value=signed) as revision_at,
            patch.object(deploy, "run"),
        ):
            self.assertEqual(deploy.publish(), signed)
        revision_at.assert_called_once_with("main@origin")

    def test_publish_rejects_rewritten_contents(self):
        with (
            patch.object(deploy, "clean_revision", side_effect=(REVISION, REVISION, "b" * 40)),
            patch.object(deploy, "jj", side_effect=("", "same-change", "same-change", "M file")),
            patch.object(deploy, "run"),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "contents changed while pushing"):
                deploy.publish()

    def test_publish_rejects_mismatched_remote_revision(self):
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "revision_at", return_value="b" * 40),
            patch.object(deploy, "run"),
        ):
            with self.assertRaisesRegex(deploy.DeployError, "does not match origin/main"):
                deploy.publish()

    def test_rebase_requires_new_plan_before_pushing(self):
        with (
            patch.object(deploy, "check_revision"),
            patch.object(deploy, "clean_revision", return_value="b" * 40),
            patch.object(deploy, "jj", side_effect=("upstream changed", "", "")),
            patch.object(deploy, "confirm", return_value=True),
            patch.object(deploy, "run") as run,
        ):
            with self.assertRaisesRegex(deploy.DeployError, "review the new deployment plan"):
                deploy.publish(REVISION)
        self.assertEqual([call.args[1] for call in run.call_args_list], ["git", "rebase"])

    def test_recovery_only_offered_for_known_release_or_key_changes(self):
        inputs = {"release": "26.11", "keys": "new", "destination": "bazzite:new"}
        recovery = deploy.Job("recovery", inputs, lambda: None)
        self.assertFalse(deploy.offer_reason(recovery, None))
        self.assertFalse(deploy.offer_reason(recovery, {"inputs": inputs}))
        self.assertFalse(deploy.offer_reason(recovery, {"inputs": dict(inputs, destination="old")}))
        self.assertEqual(deploy.offer_reason(recovery, {"inputs": dict(inputs, release="26.05")}),
                         "release")
        self.assertEqual(deploy.offer_reason(recovery, {"inputs": dict(inputs, keys="old")}), "keys")

    def test_hosts_yes_deploys_only_pending_hosts(self):
        cache = {}
        def live(job, _entry):
            return ("deployed", "") if job.name == "quicksilver" else ("pending", "old")

        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish", return_value=REVISION),
            patch.object(deploy.sys.stdin, "isatty", return_value=False),
            patch.object(deploy, "deploy_host", return_value=REVISION) as host,
            patch.object(deploy, "extra_job") as extra,
            patch.object(deploy, "live_status", side_effect=live),
        ):
            self.assertEqual(deploy.deploy("hosts", self.cache_file, cache, yes=True), 0)
        self.assertEqual([call.args[0] for call in host.call_args_list], list(deploy.HOSTS[:-1]))
        extra.assert_not_called()
        saved = deploy.load_cache(self.cache_file)
        self.assertEqual(set(saved), set(deploy.HOSTS))
        self.assertEqual(saved, cache)
        self.assertNotIn("deployed_at", saved["quicksilver"])
        for name in deploy.HOSTS[:-1]:
            entry = saved[name]
            self.assertEqual(entry["inputs"], {"revision": REVISION})
            self.assertRegex(entry["deployed_at"], r"^\d{4}-\d{2}-\d{2}T.*\+00:00$")

    def test_default_checks_everything_then_asks_then_executes_approved_jobs(self):
        events = []

        def fake_extra(name, _revision):
            return deploy.Job(name, {"keys": "new"}, lambda: events.append(("apply", name)))

        def live(job, _entry):
            events.append(("check", job.name))
            return ("unknown", "unreachable") if job.name == "quicksilver" else ("pending", "old")

        def approve(question):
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
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "publish", side_effect=publish),
            patch.object(deploy.sys.stdin, "isatty", return_value=True),
            patch.object(deploy, "deploy_host", side_effect=host),
            patch.object(deploy, "extra_job", side_effect=fake_extra),
            patch.object(deploy, "live_status", side_effect=live),
            patch.object(deploy, "confirm", side_effect=approve),
        ):
            self.assertEqual(deploy.deploy(None, self.cache_file, {}), 0)
        checks = [("check", name) for name in (*deploy.HOSTS, *deploy.EXTRAS)]
        prompts = [("ask", name) for name in (*deploy.HOSTS[:-1], *deploy.EXTRAS[:-1])]
        self.assertEqual(events, [*checks, *prompts, ("push", "main"),
                                  ("apply", "nas"), ("apply", "keenetic-keys")])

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
            patch.object(deploy, "apply_job") as apply,
        ):
            cache = {}
            self.assertEqual(deploy.deploy(None, self.cache_file, cache), 0)
        publish.assert_not_called()
        apply.assert_called_once_with(extra, REVISION, self.cache_file, cache)

    def test_actual_remote_revision_recorded_and_other_hosts_still_attempted(self):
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
            self.assertEqual(deploy.public_keys(), deploy.public_keys())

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

    def test_refresh_persists_live_results_without_rewriting_deployment_history(self):
        name = "bazzite-keys"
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
            self.assertEqual(deploy.show_status(self.cache_file, saved), 0)
        live.assert_called_once()
        self.assertIn("pending", stdout.getvalue())
        self.assertEqual(stdout.getvalue().count("1 main key missing"), 2)
        observation = saved[name].pop("observation")
        self.assertEqual(saved[name], deployment)
        self.assertEqual(observation["state"], "pending")
        self.assertRegex(observation["checked_at"], r"^\d{4}-\d{2}-\d{2}T.*\+00:00$")
        self.assertEqual(deploy.offer_reason(job, cache[name]), "1 main key missing")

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

    def test_refresh_caches_unreachable_target_as_unknown(self):
        name = "bazzite-keys"
        job = deploy.Job(name, {"keys": "desired"}, lambda: None)
        cache = {}
        deploy.record_observation(self.cache_file, cache, job, "deployed", "")
        with (
            patch.object(deploy, "HOSTS", ()),
            patch.object(deploy, "EXTRAS", (name,)),
            patch.object(deploy, "parent_revision", return_value=REVISION),
            patch.object(deploy, "jj", return_value=""),
            patch.object(deploy, "extra_job", return_value=job),
            patch.object(deploy, "live_status", side_effect=deploy.DeployError("unreachable")),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(deploy.show_status(self.cache_file, cache, refresh=True), 1)
        self.assertEqual(deploy.load_cache(self.cache_file)[name]["observation"]["state"], "unknown")

    def test_live_keys_does_not_count_commented_or_restricted_keys(self):
        job = deploy.Job("bazzite-keys", {}, lambda: None)
        with (
            patch.object(deploy, "public_keys", return_value="ssh-ed25519 first\nssh-ed25519 second\n"),
            patch.object(deploy, "live_authorized_keys", return_value=(
                "# ssh-ed25519 second\n" 'from="192.0.2.0/24" ssh-ed25519 second\n'
                "ssh-ed25519 first some comment\n"
            )),
        ):
            self.assertEqual(deploy.live_status(job, None), ("pending", "1 main key(s) missing"))

    def test_keenetic_uses_verified_endpoint_for_install_and_refresh(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(deploy, "public_keys", return_value="ssh-ed25519 first\n"),
            patch.object(deploy, "run") as run,
            patch.object(deploy, "probe", return_value=SimpleNamespace(stdout="")) as probe,
        ):
            job = deploy.extra_job("keenetic-keys", REVISION)
            job.deploy()
            deploy.live_authorized_keys("keenetic-keys")
        endpoint = ("-p", "2222", "--", "admin@192.168.1.1")
        self.assertEqual(job.desired["destination"], "admin@192.168.1.1:2222")
        self.assertEqual(run.call_args.args[-5:-1], endpoint)
        self.assertEqual(probe.call_args.args[-5:-1], endpoint)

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
        keys = "ssh-ed25519 first\n"
        job = deploy.Job("recovery", {"release": "26.11", "keys": deploy.sha256(keys.encode())},
                         lambda: None)
        with patch.object(deploy, "probe", return_value=SimpleNamespace(
            stdout="26.05.old\nmismatch\nssh-ed25519 other\n"
        )):
            self.assertEqual(deploy.live_status(job, None), (
                "pending", "26.05.old; want 26.11; SSH keys differ; boot entry or files differ"
            ))
        with patch.object(deploy, "probe", return_value=SimpleNamespace(
            stdout=f"26.11.current\nmatch\n{keys}"
        )):
            self.assertEqual(deploy.live_status(job, None), ("deployed", "26.11.current"))

    def test_explicit_recovery_records_baseline_without_publishing_hosts(self):
        job = deploy.Job("recovery", {"release": "26.11", "keys": "new"}, lambda: "bazzite:ISO")
        with (
            patch.object(deploy, "clean_revision", return_value=REVISION),
            patch.object(deploy, "extra_job", return_value=job),
            patch.object(deploy, "publish") as publish,
        ):
            self.assertEqual(deploy.deploy("recovery", self.cache_file, {}), 0)
        publish.assert_not_called()
        entry = deploy.load_cache(self.cache_file)["recovery"]
        self.assertEqual(entry["detail"], "bazzite:ISO")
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

    def test_recovery_upload_passes_size_checksum_and_raw_iso_to_receiver(self):
        data = b"example ISO data\x00\xff"
        image = self.home / "recovery.iso"
        image.write_bytes(data)

        def ssh(*args, stdin):
            self.assertEqual(args[-2], deploy.BAZZITE)
            self.assertTrue(args[-1].endswith(f"deploy-recovery-bazzite {deploy.sha256(data)} {len(data)}"))
            self.assertEqual(stdin.read(), data)

        with (
            patch.object(deploy, "build_iso", return_value=image),
            patch.object(deploy, "check_revision"),
            patch.object(deploy, "run", side_effect=ssh) as call,
        ):
            result = deploy.deploy_recovery(REVISION)
        call.assert_called_once()
        self.assertIn("/dev/nvme0n1p3", result)

    def test_recovery_receiver_uses_matching_kernel_initrd_and_boot_options(self):
        receiver = deploy.ROOT / "utils" / "deploy-recovery-bazzite.sh"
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
            ("${isoboot} init=/unknown root=fstab", False),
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
                    self.assertIn("options init=/nix/store/test-system/init root=fstab loglevel=4",
                                  result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
