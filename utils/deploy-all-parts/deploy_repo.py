from contextlib import contextmanager, nullcontext
from pathlib import Path
import tempfile

import deploy_config as cfg
import deploy_core as core


def jj(*args):
    return core.output("jj", *args)


def revision_at(revset):
    revision = jj("log", "--no-graph", "-r", revset, "-T", 'commit_id ++ "\\n"')
    if not cfg.REV_RE.fullmatch(revision):
        raise core.DeployError(f"Expected exactly one commit at {revset}.")
    return revision


def working_copy():
    # Read cleanliness and the parent from the same Jujutsu snapshot.
    state, *parents = jj(
        "log", "--no-graph", "--color", "never", "-r", "@",
        "-T", 'self.empty() ++ "\\n" ++ self.parents().map(|p| p.commit_id()).join("\\n")',
    ).split("\n")
    if len(parents) != 1 or not cfg.REV_RE.fullmatch(parents[0]):
        raise core.DeployError("Expected exactly one commit at @-.")
    if state not in ("true", "false"):
        raise core.DeployError("Could not determine whether the Jujutsu working copy is clean.")
    return parents[0], state == "false"


@contextmanager
def temporary_workspace(revision):
    with tempfile.TemporaryDirectory(prefix="i4-deploy-") as tmp:
        directory = Path(tmp).resolve()
        workspace = directory / "checkout"
        name = directory.name
        try:
            core.run("jj", "workspace", "add", "--colocate", "--sparse-patterns", "full",
                     "--name", name, "--revision", revision, str(workspace))
            yield workspace
        finally:
            if (workspace / ".jj").exists():
                core.run("jj", "--ignore-working-copy", "workspace", "forget", name)


@contextmanager
def revision_workspace(revset):
    revision = revision_at(revset)
    source = core.ROOT
    with temporary_workspace(revision) as workspace:
        try:
            core.ROOT, core.WORKSPACE_SOURCE = workspace, source
            check_revision(revision)
            print(f"Using Jujutsu revision {revision[:12]} in {workspace}", flush=True)
            yield
        finally:
            core.ROOT, core.WORKSPACE_SOURCE = source, None


def clean_revision():
    revision, dirty = working_copy()
    if dirty:
        changes = jj("diff", "--summary", "--color", "never")
        raise core.DeployError(f"Repository has uncommitted or untracked changes:\n{changes}")
    return revision


def check_revision(expected):
    if clean_revision() != expected:
        raise core.DeployError("The deployment revision changed during the run. Start again.")


def prepare_publish(expected):
    check_revision(expected)
    core.run("jj", "git", "fetch", "--remote", "origin", "--branch", "main")
    remote_only = "@-..main@origin"
    if changes := jj("log", "--no-graph", "--color", "never", "-r", remote_only,
                     "-T", 'commit_id.short() ++ " " ++ description.first_line() ++ "\\n"'):
        print(f"origin/main has commits not in the deployment target (@-):\n{changes}")
        if core.WORKSPACE_SOURCE is not None:
            raise core.DeployError("The selected revision does not contain origin/main. "
                              "Select a newer revision; nothing was pushed.")
        if core.non_interactive.get():
            raise core.DeployError("Rebase onto origin/main separately and rerun; nothing was pushed.")
        if not core.confirm("Rebase local changes onto origin/main first?", default=True):
            raise core.DeployError("Deployment cancelled; nothing was pushed.")
        core.run("jj", "rebase", "-r", "main@origin..@", "--onto", "main@origin")
        if jj("log", "--no-graph", "-r", "conflicts() & (main@origin..@)", "-T", "commit_id"):
            raise core.DeployError("Rebase left conflicts. Resolve them before deploying.")
        if jj("log", "--no-graph", "-r", remote_only, "-T", "commit_id"):
            raise core.DeployError("Deployment target still does not contain origin/main.")
    if clean_revision() != expected:
        raise core.DeployError("Rebased onto origin/main. Rerun to review the new deployment plan; nothing was pushed.")


def publish(revision):
    check_revision(revision)
    if jj("log", "--no-graph", "-r", "@-..main@origin", "-T", "commit_id"):
        raise core.DeployError("origin/main advanced since review. Rerun before pushing.")
    core.run("jj", "bookmark", "move", "main", "--to", revision)
    core.run("jj", "git", "push", "--remote", "origin", "--bookmark", "main")
    # Jujutsu can sign on push, rewriting the commit's Git ID and @-.
    published = clean_revision()
    if published != revision:
        before = jj("log", "--no-graph", "-r", revision, "-T", "change_id")
        after = jj("log", "--no-graph", "-r", published, "-T", "change_id")
        if before != after or jj("diff", "--from", revision, "--to", published, "--summary"):
            raise core.DeployError("The deployment change or its contents changed while pushing. Review and retry.")
        print(f"Using published revision {published[:12]} (was {revision[:12]} before push).", flush=True)
    if revision_at("main@origin") != published:
        raise core.DeployError("The deployment revision does not match origin/main after the push.")
    return published


@contextmanager
def flake_ref(revision):
    # Follow the worktree's HEAD without including dirty files.
    checkout = nullcontext(core.ROOT) if (core.ROOT / ".git").exists() else temporary_workspace(revision)
    with checkout as workspace:
        yield f"git+{workspace.as_uri()}?ref=HEAD"
