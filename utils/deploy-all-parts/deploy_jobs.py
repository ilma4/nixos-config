from collections.abc import Callable
from dataclasses import dataclass
import re

import deploy_audit as inventory
import deploy_bc250 as bc250
import deploy_config as cfg
import deploy_core as core
import deploy_github as github
import deploy_hosts as hosts
import deploy_kindle as kindle
import deploy_keys as ssh_keys
import deploy_recovery as recovery
import deploy_repo as repo
import deploy_tailscale as tailscale


@dataclass(frozen=True)
class Job:
    name: str
    desired: dict[str, str]
    deploy: Callable[..., str | None] | None = None  # Inventories are read-only.
    review: Callable[[], dict] | None = None


def extra_job(name, revision):
    if name == cfg.BC250_JOB:
        receiver, payloads = bc250.bc250_bundle()
        desired = {"receiver": core.sha256(receiver.encode()), "destination": cfg.BC250}
        desired.update({scope: core.sha256(payload.encode()) for scope, payload in payloads.items()})
        return Job(name, desired, lambda: bc250.deploy_bc250(receiver, payloads))
    if name == "tailscale":
        return Job(name, {"config": tailscale.tailscale_fingerprint()}, tailscale.deploy_tailscale)
    if name == "kindle":
        keys = ssh_keys.public_keys()
        source = kindle.foot_terminfo_source()
        rss_text = kindle.rss_config_text()
        desired = {"keys": ssh_keys.key_fingerprint(keys), "terminfo": core.sha256(source.encode()),
                   "rss": core.sha256(rss_text.encode()), "destination": f"{cfg.KINDLE}:{cfg.KINDLE_PORT}"}
        return Job(name, desired, lambda: kindle.deploy_kindle(keys, source, rss_text))
    key_job = cfg.KEY_CLEANUP_JOBS.get(name, name)
    remove_extra = name in cfg.KEY_CLEANUP_JOBS
    # Distinguish separate actions from cached observations that measured both.
    action = "remove-extra" if remove_extra else "deploy"
    if key_job == cfg.GITHUB_KEY_JOB:
        keys = ssh_keys.public_keys("github-pub-keys")
        desired = {"keys": ssh_keys.key_fingerprint(keys), "destination": f"{github.GITHUB_LOGIN}@{github.GITHUB_HOST}", "action": action}
        return Job(name, desired, lambda review=None: github.deploy_github_keys(keys, review, remove_extra=remove_extra),
                   lambda: github.review_github_keys(keys, remove_extra=remove_extra))
    keys = ssh_keys.public_keys()
    desired = {"keys": ssh_keys.key_fingerprint(keys)}
    if name == "recovery":
        with repo.flake_ref(revision) as flake:
            release = core.output("nix", "eval", "--no-update-lock-file", "--raw",
                                  f"{flake}#nixosConfigurations.bc250-recovery.config.system.nixos.release")
        if not re.fullmatch(r"\d{2}\.\d{2}", release):
            raise core.DeployError(f"Unexpected NixOS release: {release!r}")
        desired.update(release=release, destination=f"{cfg.BC250}:{cfg.RECOVERY_PARTITION}")
        return Job(name, desired, lambda: recovery.deploy_recovery(revision))
    target, port = ssh_keys.key_target(key_job)
    desired.update(action=action, destination=f"{target}:{port}" if key_job == "keenetic-keys" and port else target)
    protected = ssh_keys.protected_keys(key_job)
    if keys.keys() & protected.keys():
        raise core.DeployError("A restricted service key must not also be configured as a main key.")
    if protected:
        desired["protected"] = ssh_keys.key_fingerprint(entry.line for entry in protected.values())
    apply = ssh_keys.remove_extra_keys if remove_extra else ssh_keys.deploy_keys
    return Job(name, desired, lambda review=None: apply(key_job, target, port, keys, review, protected=protected),
               lambda: ssh_keys.review_keys(key_job, target, keys, protected=protected, remove_extra=remove_extra))


def live_status(job, entry):
    name = job.name
    if name == cfg.BC250_JOB:
        return bc250.live_bc250()
    if name in cfg.NIX_HOSTS:
        return hosts.live_host(job, entry)
    if inventory.is_audit(name):
        return inventory.live_audit(name, job.desired["revision"])
    key_job = cfg.KEY_CLEANUP_JOBS.get(name, name)
    remove_extra = name in cfg.KEY_CLEANUP_JOBS
    if key_job == cfg.GITHUB_KEY_JOB:
        return github.live_github_keys(remove_extra)
    if key_job in cfg.KEY_JOBS:
        return ssh_keys.live_keys(key_job, job, remove_extra)
    if name == "kindle":
        return kindle.live_kindle(ssh_keys.public_keys(), kindle.foot_terminfo_source(),
                                  kindle.rss_config_text())
    if name == "tailscale":
        return tailscale.live_tailscale()
    return recovery.live_recovery(job)


def target_job(name, revision):
    if name in cfg.NIX_HOSTS:
        return Job(name, {"revision": revision}, lambda: hosts.deploy_host(name, revision))
    if inventory.is_audit(name):
        return Job(name, {"revision": revision})
    return extra_job(name, revision)
