#!/usr/bin/env python3
"""Deploy hosts and optional infrastructure; track last successful deployments."""

import argparse
from contextlib import nullcontext
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib" / "deploy-all"))

from deploy_mux import (
    WORKER_PENDING,
    WORKER_UNAVAILABLE,
    color_state as terminal_color,
    multiplex,
    target_groups,
    worker_state,
)

import deploy_audit as inventory
import deploy_cache as storage
import deploy_config as cfg
import deploy_core as core
import deploy_hosts as hosts
import deploy_jobs as targets
import deploy_repo as repo
import deploy_tailscale as tailscale


def color_state(state, label):
    return label if core.non_interactive.get() else terminal_color(state, label)


def deployment_groups():
    local = inventory.local_output()
    audit_labels = {}
    for name in inventory.audit_targets(cfg.AUDIT_APPS):
        host, app = name.rsplit("-", 1)
        audit_labels[name] = (local if host == cfg.LOCAL else host, app)
    return {
        **cfg.TARGET_GROUPS,
        **{name: (name.removesuffix("-keys"), "keys") for name in cfg.KEY_JOBS},
        **{name: (add.removesuffix("-keys"), "keys-remove-extra") for name, add in cfg.KEY_CLEANUP_JOBS.items()},
        **{host: (local if host == cfg.LOCAL else host, "config") for host in cfg.NIX_HOSTS},
        **audit_labels,
    }


def config_targets():
    # When run on a configured host, keep its local job, not its remote twin.
    local = inventory.local_output()
    return tuple(name for name in cfg.HOSTS if cfg.LOCAL not in cfg.HOSTS or name != local)


def all_target_names():
    return (*config_targets(), *cfg.EXTRAS, *inventory.audit_targets(cfg.AUDIT_APPS))


def target_catalog():
    """Public selectors map to existing job IDs, so old caches remain valid."""
    labels = deployment_groups()
    leaves = {}
    groups = {name: [] for name in ("all", "hosts", *cfg.KEY_SELECTIONS, *cfg.AUDIT_APPS)}
    selectors = {}
    for job in all_target_names():
        if job in labels:
            group, member = labels[job]
            selector = f"{group}.{member}"
            groups.setdefault(group, []).append(selector)
        else:
            selector = job
        selectors[job] = selector
        leaves[selector] = job
    groups["hosts"] = [selectors[job] for job in config_targets()]
    for name, jobs in cfg.KEY_SELECTIONS.items():
        groups[name] = [selectors[job] for job in jobs if job in selectors]
    for app in cfg.AUDIT_APPS:
        groups[app] = [selectors[job] for job in selectors if job.endswith(f"-{app}")]
    groups["all"] = ["hosts", *(selectors[job] for job in cfg.EXTRAS), *cfg.AUDIT_APPS]

    local = inventory.local_output()
    short_host = cfg.LOCAL.removeprefix("local:").split(".")[0]
    if local in groups:
        for alias in ("local", short_host):
            if alias not in groups and alias not in leaves:
                groups[alias] = [local]
                leaves.update({f"{alias}.{selector.removeprefix(local + '.')}": leaves[selector]
                               for selector in groups[local]})
    return leaves, groups


def expand_targets(requested):
    """Expand nested groups in order, returning each job ID at most once."""
    leaves, groups = target_catalog()
    legacy = set(leaves.values())
    expanded = {}

    def visit(item, active):
        if item in groups:
            if item in active:
                raise ValueError(f"cyclic deployment group: {' -> '.join((*active, item))}")
            for member in groups[item]:
                visit(member, (*active, item))
        elif item in leaves or item in legacy:
            expanded[leaves.get(item, item)] = None
        else:
            raise ValueError(f"unknown deployment target: {item}")

    for item in requested:
        visit(item, ())
    return tuple(expanded)


def refresh_job(path, cache, job, **probe_options):
    try:
        state, detail = targets.live_status(job, cache.get(job.name, {}), **probe_options)
    except core.COMMAND_ERRORS as error:
        state, detail = ("unavailable" if core.target_unavailable(error) else "unknown"), str(error)
    return storage.record_observation(path, cache, job, state, detail)


def status_row(name, last, state, detail="", *, checked_at=None, reason=""):
    label = f"{state} ({reason})" if reason else state
    label = color_state(state, f"{label:30}")
    if checked_at:
        detail = f"checked {checked_at}" + (f" — {detail}" if detail else "")
    return f"{name:24} {label} {last}" + (f"  {detail}" if detail else "")


def summary_targets(names):
    for group, members in target_groups(names, deployment_groups()):
        # A standalone config doesn't need a redundant heading and child row.
        if group and not (len(members) == 1 and members[0][1] == "config"):
            print(f"{group}:", flush=True)
            yield from ((name, f"  {label}") for name, label in members)
        else:
            yield from ((name, f"{group}.{label}" if group else name) for name, label in members)


def print_status(name, last, state, detail="", **kwargs):
    first, *rest = detail.splitlines() or [""]
    print(status_row(name, last, state, first, **kwargs), flush=True)
    for line in rest:
        print(f"    {line}", flush=True)


def observe_target(path, revision, name, *, cache=None, plan=None, shared_key_checks=(), batch_audit=False):
    last = "read-only" if inventory.is_audit(name) else "never recorded"
    try:
        if cache is None:
            cache = storage.load_cache(path)
        last = cache.get(name, {}).get("deployed_at", last)
        # Reuse inputs between job construction and the live check. Share Nix
        # evaluations across workers only in this private refresh directory;
        # planning and apply still re-derive inputs to catch edits.
        with core.shared_inputs(snapshot_dir=plan.parent if plan is not None else None):
            job = targets.target_job(name, revision)
            key_job = cfg.KEY_CLEANUP_JOBS.get(name, name)
            probe_options = {}
            if batch_audit:
                probe_options["batch_audit"] = True
            if key_job in shared_key_checks:
                def read_keys(scope, probe):
                    return core.shared_snapshot(plan.with_name(f"{key_job}.{scope}.probe"), probe)
                probe_options["read_keys"] = read_keys
            check = refresh_job(path, cache, job, **probe_options)
    except core.COMMAND_ERRORS as error:
        check = {"state": "unavailable" if core.target_unavailable(error) else "unknown", "detail": str(error)}
    return dict(check, last=last)


def report_refresh_result(name, check, prefix=""):
    state, detail = check["state"], check["detail"]
    print(f"{prefix}{name}: {detail.splitlines()[0] if detail else state}", flush=True)
    return {"unknown": 1, "unavailable": WORKER_UNAVAILABLE, "pending": WORKER_PENDING}.get(state, 0)


def refresh_worker(plan, path, revision, name, *, shared_key_checks=(), batch_audit=False):
    print(f"Checking {name}…", flush=True)
    check = observe_target(path, revision, name, plan=plan, shared_key_checks=shared_key_checks,
                           batch_audit=batch_audit)
    result_file(plan, name).write_text(json.dumps(check))
    return report_refresh_result(name, check)


def check_status_targets(names, revision, path, cache):
    # BC250's headless probe captures its own output. Skip worker startup for
    # this standalone check, without changing how other status jobs are run.
    if not core.non_interactive.get() or names != (cfg.BC250_JOB,):
        return check_targets(names, revision, path, cache)
    name, = names
    print(f"{time.strftime('%H:%M:%S')}  {name}: running", flush=True)
    print(f"[{name}] Checking {name}…", flush=True)
    check = observe_target(path, revision, name, cache=cache)
    state = worker_state(report_refresh_result(name, check, prefix=f"[{name}] "))
    print(f"{time.strftime('%H:%M:%S')}  {name}: {state}", flush=True)
    return {name: check}


def cached_tailscale_check(revision, entry):
    if not entry:
        return None
    try:
        job = targets.target_job("tailscale", revision)
    except core.COMMAND_ERRORS:
        return None  # Let the worker report the error.
    check = storage.matching_observation(job, entry)
    # A successful apply clears the old observation and is a fresh baseline.
    if "observation" not in entry and entry.get("inputs") == job.desired:
        check = {"inputs": job.desired, "checked_at": entry["deployed_at"], "state": "deployed", "detail": ""}
    if not check or check["state"] not in ("deployed", "pending"):
        return None
    return storage.recent_tailscale_check(check, entry)


def check_targets(names, revision, path, cache, *, reuse_tailscale=False):
    checks = dict.fromkeys(names)
    if reuse_tailscale and "tailscale" in checks:
        checks["tailscale"] = cached_tailscale_check(revision, cache.get("tailscale"))
    deps = {name: [] for name, check in checks.items() if check is None}
    if not deps:
        return checks
    with tempfile.TemporaryDirectory(prefix="i4-status-") as tmp:
        plan = Path(tmp) / "plan.json"
        states = run_workers(plan, path, revision, deps, [], operation="refresh")
        cache.update(storage.load_cache(path))
        for name in deps:
            result = result_file(plan, name)
            last = cache.get(name, {}).get("deployed_at", "read-only" if inventory.is_audit(name) else "never recorded")
            if result.exists():
                check = json.loads(result.read_text())
                if states[name] not in ("completed", "pending") and check["state"] not in cfg.STATUS_ERRORS:
                    check = dict(last=last, state="unknown", detail="worker did not finish the check")
                checks[name] = check
            else:
                checks[name] = dict(last=last, state="unknown", detail="worker produced no result")
    return checks


def show_status(path, cache, *, refresh=False, audit=None, names=None):
    revision, dirty = repo.working_copy()
    if names is not None:
        selected = tuple(names)
    elif audit:
        selected = inventory.audit_targets((audit,))
    else:
        selected = all_target_names()
    print(f"Live status (last success dates from {path})" if refresh
          else f"Cached status (not a live check): {path}", flush=True)
    if dirty:
        print("Working copy is dirty: Nix hosts and the recovery release use @-; other inputs use this checkout.")
    if refresh:
        checks = check_status_targets(selected, revision, path, cache)
        print("\nLive status summary:")
        for name, label in summary_targets(checks):
            check = checks[name]
            print_status(label, check["last"], check["state"], check["detail"], checked_at=check.get("checked_at"))
        return int(any(check["state"] in cfg.STATUS_ERRORS for check in checks.values()))
    failed = False
    # Share input derivations across targets: every key job needs the same
    # two nix evals, kindle and BC250 share the same public keys, and so on.
    with core.shared_inputs():
        for name, label in summary_targets(selected):
            entry = cache.get(name, {})
            last = entry.get("deployed_at", "read-only" if inventory.is_audit(name) else "never recorded")
            if "inputs" not in entry and "observation" not in entry:
                # Unrecorded: reporting that needs no desired-input derivation.
                print(status_row(label, last, "unrecorded", entry.get("detail", "")), flush=True)
                continue
            try:
                job = targets.target_job(name, revision)
            except core.COMMAND_ERRORS as error:
                print(status_row(label, last, "unknown", str(error)), flush=True)
                failed = True
                continue
            check = storage.matching_observation(job, entry)
            if check:
                print_status(label, last, check["state"], check["detail"], checked_at=check["checked_at"])
                failed |= check["state"] in cfg.STATUS_ERRORS
                continue
            reason = ""
            if "inputs" not in entry:
                state = "unrecorded"
            elif changed := storage.changes(job, entry):
                state, reason = "pending", ", ".join(changed)
            else:
                state = "deployed"
            detail = entry.get("detail", "")
            if "observation" in entry:
                detail = " — ".join(filter(None, (detail, "latest check used different inputs")))
            print(status_row(label, last, state, detail, reason=reason))
    return int(failed)


def deployment_plan(names, revision, path, cache, summary, *, refresh=False):
    candidates = []
    print(f"Checking deployment targets for {revision[:12]}:", flush=True)
    checks = check_targets(names, revision, path, cache, reuse_tailscale=not refresh)
    # Re-deriving desired inputs to guard against drift after the live
    # checks should still share derivations across pending targets.
    with core.shared_inputs():
        for name, check in checks.items():
            state, detail = check["state"], check["detail"]
            if inventory.is_audit(name):
                summary.append((name, state, detail))
                continue
            if "inputs" in check and (state == "pending" or (state == "unknown" and name == cfg.LOCAL)):
                try:
                    job = targets.target_job(name, revision)
                    if job.desired != check["inputs"]:
                        raise core.DeployError("Inputs changed after the live check; rerun before deploying this target.")
                except core.COMMAND_ERRORS as error:
                    state, detail = "unknown", str(error)
                else:
                    if state == "unknown":
                        # Offer a local rebuild even if its active revision is unknown.
                        candidates.append(job)
                        detail += "; can rebuild to establish a baseline"
                    elif storage.offer_reason(job, cache[name]):
                        candidates.append(job)
                    else:
                        detail += "; not offered automatically (use the explicit recovery command)"
            if state == "unavailable" or (state == "unknown" and core.non_interactive.get()):
                summary.append((name, state, detail))
            source = f" (cached, {check['checked_at']})" if check.get("cached") else ""
            print(f"  {name}: {color_state(state, state)}{source}" + (f" — {detail}" if detail else ""), flush=True)
    return candidates


def apply_job(name, desired, revision, path, cache, review):
    repo.check_revision(revision)
    current = targets.target_job(name, revision)
    if current.deploy is None:
        raise core.DeployError(f"{name} is read-only")
    if current.desired != desired and name not in cfg.NIX_HOSTS:
        raise core.DeployError("Inputs changed since the plan. Review a new plan before deploying.")
    detail = current.deploy() if review is None else current.deploy(review)
    if name in cfg.NIX_HOSTS:
        generation = hosts.current_generation() if name == cfg.LOCAL else None
        actual = targets.Job(name, {"revision": detail}, current.deploy)
        storage.record(path, cache, actual, detail, detail, generation=generation)
        if detail != revision:
            raise core.DeployError(f"switched to {detail}, not requested revision {revision}")
    else:
        repo.check_revision(revision)
        if current.desired != targets.extra_job(name, revision).desired:
            raise core.DeployError("Inputs changed during deployment; success was not recorded.")
        storage.record(path, cache, current, revision, detail)
        print(f"{name}: deployment recorded.")
    return detail


def deploy(selection, path, cache, *, yes=False, refresh=False, selected_hosts=None, names=None):
    summary = []
    try:
        return deploy_targets(selection, path, cache, yes, summary, refresh=refresh, selected_hosts=selected_hosts, names=names)
    except core.COMMAND_ERRORS as error:
        summary.append(("deployment", "unavailable" if core.target_unavailable(error) else "failed", str(error)))
        raise
    except KeyboardInterrupt:
        summary.append(("deployment", "interrupted", "see output above for any partial changes"))
        raise
    finally:
        print("\nDeployment summary:", flush=True)
        results = {name: (state, detail) for name, state, detail in summary}
        for name, label in summary_targets(results):
            state, detail = results[name]
            lines = str(detail).splitlines() if detail else []
            print(f"{label:24} {color_state(state, state)}" + (f" — {lines[0]}" if lines else ""), flush=True)
            for line in lines[1:]:
                print(f"  {'':24}   {line}", flush=True)
        if not summary:
            print("  Nothing deployed.", flush=True)


def extra_jobs(names, revision):
    # Reuse common Nix evaluations only while building this plan. Apply
    # workers still derive the current inputs independently before deploying.
    with core.shared_inputs():
        return [targets.extra_job(name, revision) for name in names]


def deploy_targets(selection, path, cache, yes, summary, *, refresh=False, selected_hosts=None, names=None):
    revision = repo.clean_revision()
    if names is not None and core.non_interactive.get():
        names = tuple(name for name in names if name not in cfg.KEY_CLEANUP_JOBS)
    if names is not None and not any(name in cfg.NIX_HOSTS or inventory.is_audit(name) for name in names):
        # Explicitly named extras only: deploy directly, without a preflight
        # check, as a bare leaf/group target did before (e.g. `deploy recovery`).
        jobs = extra_jobs(names, revision)
    elif names is None and selection not in (None, "deploy", "hosts"):
        jobs = extra_jobs(cfg.KEY_SELECTIONS.get(selection, (selection,)), revision)
    else:
        # The default, `hosts`, and any selection with a Nix host or audit
        # target: check live, then offer only the pending targets.
        if names is not None:
            selected = list(names)
        elif selection == "hosts":
            selected = config_targets() if selected_hosts is None else selected_hosts
        else:
            selected = all_target_names()
        # Don't start a second switch via SSH when running on that host.
        local_host = inventory.local_output()
        selected = [name for name in selected if name not in cfg.NIX_HOSTS or name != local_host]
        if core.non_interactive.get():
            selected = [name for name in selected if name not in cfg.KEY_CLEANUP_JOBS]
        candidates = deployment_plan(selected, revision, path, cache, summary, refresh=refresh)
        if candidates and not (yes or sys.stdin.isatty()):
            raise core.DeployError("No changes applied. Use a terminal to approve the plan, or rerun with --yes.")
        jobs = []
        for job in candidates:
            if job.name in cfg.KEY_CLEANUP_JOBS:
                target = cfg.KEY_CLEANUP_JOBS[job.name].removesuffix("-keys")
                approved = core.confirm(f"Review extra keys on {target} for removal?", default=False)
            else:
                approved = yes or core.confirm(f"Deploy {job.name}?", default=job.name != "recovery")
            if approved:
                jobs.append(job)
            else:
                summary.append((job.name, "skipped", "not approved"))
        if not jobs:
            print("Nothing selected; nothing was pushed or deployed.")
            return deployment_exit(0, summary)
    repo.check_revision(revision)
    with tempfile.TemporaryDirectory(prefix="i4-deploy-plan-") as tmp:
        result = execute_plan(jobs, revision, path, cache, summary, Path(tmp))
        return deployment_exit(result, summary)


def deployment_exit(result, summary):
    if not result and core.non_interactive.get():
        # A successful local rebuild can replace an unknown preflight state.
        latest = {name: state for name, state, _ in summary}
        return int(any(state in cfg.STATUS_ERRORS for state in latest.values()))
    return result


PUSH = "origin/main"


def execute_plan(jobs, revision, path, cache, summary, directory):
    deps = {}
    push = any(job.name in cfg.NIX_HOSTS for job in jobs)
    if push:
        repo.prepare_publish(revision)
        deps[PUSH] = [cfg.GITHUB_KEY_JOB] if any(job.name == cfg.GITHUB_KEY_JOB for job in jobs) else []
    specs = {}
    for job in jobs:
        review = job.review() if job.review else None
        if job.name == "tailscale":
            saved = directory / "terraform.plan"
            core.run(*tailscale.terraform_command("save-plan"), str(saved), env=tailscale.terraform_environment())
            if not core.non_interactive.get() and not core.confirm("Apply this Tailscale plan?", default=True):
                summary.append((job.name, "skipped", "plan not approved"))
                continue
            review = {"plan": str(saved)}
        # A signed push can rewrite @-. Keep revision-sensitive work on one side
        # of this barrier, including extras that check the revision after apply.
        deps[job.name] = [PUSH] if push and job.name != cfg.GITHUB_KEY_JOB else []
        specs[job.name] = [job.desired, review]
    if not deps:
        return 0
    # Install and verify the replacement keys before retiring any extras.
    for cleanup, add in cfg.KEY_CLEANUP_JOBS.items():
        if cleanup in deps and add in deps:
            deps[cleanup].append(add)
    if cfg.LOCAL.split(".")[0] == "local:msi-modern" and cfg.LOCAL in deps and "nas" in deps and hosts.nas_uses_laptop():
        deps["nas"].append(cfg.LOCAL)
    nas = cfg.LOCAL if cfg.LOCAL.split(".")[0] == "local:nas" else "nas"
    if nas in deps and "tailscale" in deps:
        # Route/ACL changes must precede NAS advertisement (infra/tailscale/README.md).
        deps[nas].append("tailscale")
    plan = directory / "plan.json"
    states = run_workers(plan, path, revision, deps, summary, operation="deploy", specs=specs)
    cache.update(storage.load_cache(path))
    for name, state in states.items():
        detail = result_file(plan, name)
        summary.append((name, state, detail.read_text() if detail.exists() else
                        "prerequisite failed" if state == "blocked" else ""))
    return int(any(state != "completed" for state in states.values()))


def result_file(plan, name):
    return plan.parent / (name.replace("/", "-") + ".result")


def run_workers(plan, path, revision, deps, history, *, operation, specs=None):
    shared_key_checks = [add for cleanup, add in cfg.KEY_CLEANUP_JOBS.items()
                         if operation == "refresh" and cleanup in deps and add in deps]
    batched_audits = [name for name in deps if operation == "refresh" and inventory.is_audit(name)
                      and all(f"{name.rsplit('-', 1)[0]}-{app}" in deps for app in inventory.AUDIT_SETTINGS)]
    plan.write_text(json.dumps(dict(root=str(core.ROOT), source=str(core.WORKSPACE_SOURCE or ""),
                                    revision=revision, cache=str(path), operation=operation, specs=specs,
                                    shared_key_checks=shared_key_checks, batched_audits=batched_audits,
                                    non_interactive=core.non_interactive.get())))
    commands = {name: [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", str(plan), name]
                for name in deps}
    return multiplex(commands, deps, history, groups=deployment_groups(), plain=core.non_interactive.get())


def worker(plan, name):
    data = json.loads(plan.read_text())
    token = core.non_interactive.set(data.get("non_interactive", False))
    try:
        return run_worker(plan, name, data)
    finally:
        core.non_interactive.reset(token)


def run_worker(plan, name, data):
    core.ROOT = Path(data["root"])
    core.WORKSPACE_SOURCE = Path(data["source"]) if data["source"] else None
    revision = data["revision"]
    path = Path(data["cache"])
    if data["operation"] == "refresh":
        return refresh_worker(plan, path, revision, name, shared_key_checks=data.get("shared_key_checks", ()),
                              batch_audit=name in data.get("batched_audits", ()))
    if data["operation"] != "deploy":
        raise core.DeployError("Unknown worker operation")
    try:
        if name == PUSH:
            detail = repo.publish(revision)
        else:
            published = result_file(plan, PUSH)
            if published.exists():
                revision = published.read_text()
            desired, review = data["specs"][name]
            detail = apply_job(name, desired, revision, path, storage.load_cache(path), review) or ""
    except core.COMMAND_ERRORS as error:
        unavailable = core.target_unavailable(error)
        detail = "SSH connection or access failed; see job output." if unavailable and (
            isinstance(error, subprocess.CalledProcessError)
        ) else str(error)
        result_file(plan, name).write_text(detail)
        print(detail, file=sys.stderr)
        return WORKER_UNAVAILABLE if unavailable else 1
    result_file(plan, name).write_text(detail)
    if detail:
        print(detail, flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    local_host = cfg.LOCAL.removeprefix("local:").split(".")[0]
    host_choices = {name: name for name in cfg.HOSTS if name != cfg.LOCAL}
    if local_host != cfg.BC250_JOB:
        host_choices[local_host] = cfg.LOCAL
    output = inventory.local_output()
    if output != cfg.BC250_JOB:
        host_choices[output] = cfg.LOCAL
    host_choices["local"] = cfg.LOCAL
    parser.add_argument("target", nargs="?",
                        help="mode: status, deploy, hosts; or a target or group "
                             "(implies deploy; audit-only selections are read-only)")
    parser.add_argument("targets", nargs="*",
                        help="targets (e.g. nas.config, nas.zed) or groups (e.g. nas, hosts, keys, all) "
                             "after deploy/status; groups expand recursively; "
                             "no targets means all targets")
    parser.add_argument("--list-targets", action="store_true", help="list target and group selectors")
    parser.add_argument("--host", action="append", choices=host_choices,
                        help="with 'hosts', check and deploy only this host (repeatable)")
    parser.add_argument("--refresh", action="store_true",
                        help="check live status or force a live Tailscale check during deployment preflight")
    parser.add_argument("--yes", action="store_true",
                        help="approve the deployment plan; extra keys always require individual approval")
    parser.add_argument("--non-interactive", action="store_true",
                        help="force plain logs without prompts (automatic if stdin or stdout is not a terminal)")
    revision = parser.add_mutually_exclusive_group()
    revision.add_argument("--revision", metavar="REVSET",
                          help="run in a temporary workspace at the selected Jujutsu revision")
    revision.add_argument("--parent", dest="revision", action="store_const", const="@-",
                          help="alias for --revision @-")
    args = parser.parse_args()
    if args.list_targets:
        leaves, groups = target_catalog()
        for name in sorted(leaves.keys() | groups.keys()):
            print(f"{name}:{'target group' if name in groups else 'individual target'}")
        return 0
    selection = args.target
    # The first positional is a mode or a legacy bare target; every
    # positional after it is a deployment target (leaf or group).
    if selection in ("status", "deploy", "hosts"):
        mode, requested = selection, args.targets
    elif selection is None:
        mode, requested = "deploy", []
    else:
        mode, requested = "deploy", [selection, *args.targets]
    refresh = args.refresh
    names = None
    if requested:
        try:
            names = expand_targets(requested)
        except ValueError as error:
            parser.error(str(error))
    # Bare audit selectors stay live, read-only checks, as before.
    if (mode == "deploy" and selection != "deploy" and names is not None
            and all(inventory.is_audit(name) for name in names)):
        mode, refresh = "status", True
    if args.host and (selection != "hosts" or args.targets):
        parser.error("--host requires the hosts target")
    selected_hosts = tuple(dict.fromkeys(host_choices[name] for name in args.host)) if args.host else None
    if args.refresh and mode == "hosts":
        parser.error("--refresh is only supported with status or deploy")
    if args.yes and mode == "status":
        parser.error("--yes requires a deployment target")
    non_interactive = args.non_interactive or not (sys.stdin.isatty() and sys.stdout.isatty())
    if non_interactive and mode != "status":
        if not args.yes:
            parser.error("non-interactive deployments require --yes")
        if any(name == "keys-remove-extra" or name in cfg.KEY_CLEANUP_JOBS
               or name.endswith(".keys-remove-extra") for name in requested):
            parser.error("key removal requires interactive per-key approval")
    token = core.non_interactive.set(non_interactive)
    try:
        return run_command(args, selection, mode, refresh, names, selected_hosts)
    finally:
        core.non_interactive.reset(token)


def run_command(args, selection, mode, refresh, names, selected_hosts):
    path = storage.cache_file()
    checkout = repo.revision_workspace(args.revision) if args.revision is not None else nullcontext()
    try:
        if mode == "status" and not refresh and args.revision is None:
            if names is not None:
                return show_status(path, storage.load_cache(path), names=names)
            return show_status(path, storage.load_cache(path))
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (path.parent / "deploy.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise core.DeployError("Another deployment or status refresh is already running on this machine.") from error
            with checkout:
                if mode == "status":
                    status_kwargs = {"refresh": refresh}
                    if names is not None:
                        status_kwargs["names"] = names
                    return show_status(path, storage.load_cache(path), **status_kwargs)
                deploy_kwargs = {"yes": args.yes, "refresh": refresh, "selected_hosts": selected_hosts}
                if names is not None:
                    deploy_kwargs["names"] = names
                return deploy(selection, path, storage.load_cache(path), **deploy_kwargs)
    except core.COMMAND_ERRORS as error:
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nDeployment interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        sys.exit(worker(Path(sys.argv[2]), sys.argv[3]))
    sys.exit(main())
