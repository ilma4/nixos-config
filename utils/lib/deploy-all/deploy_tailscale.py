import json
import os
import shutil
import sys

import deploy_core as core


def tailscale_fingerprint(shared=None):
    return core.cached(shared, ("tailscale_fingerprint",), _tailscale_fingerprint)


def _tailscale_fingerprint():
    directory = core.ROOT / "infra" / "tailscale"
    files = sorted(p for p in directory.iterdir() if p.is_file() and (
        p.name.endswith((".tf", ".tf.json", ".auto.tfvars", ".auto.tfvars.json"))
        or p.name in {".terraform.lock.hcl", "policy.hujson", "terraform.sh"}
        or p.name in {"terraform.tfvars", "terraform.tfvars.json"}
    ))
    # Include variable overrides without saving their values in the cache.
    env = {k: v for k, v in os.environ.items() if k.startswith("TF_VAR_")}
    inputs = {p.name: core.sha256(p.read_bytes()) for p in files}
    return core.sha256(json.dumps([inputs, env], sort_keys=True).encode())


def terraform_command(action):
    if any(value and (key.startswith("TF_CLI_ARGS") or key in {"TF_WORKSPACE", "TF_DATA_DIR"})
           for key, value in os.environ.items()):
        raise core.DeployError("Unset Terraform CLI, workspace and data-directory overrides first.")
    if missing := [tool for tool in ("terraform", "sops") if not shutil.which(tool)]:
        raise core.DeployError(f"Missing from PATH: {', '.join(missing)}. Run nix develop or reload direnv.")
    return ("./infra/tailscale/terraform.sh", action)


def deploy_tailscale(review=None):
    command = (*terraform_command("apply-plan"), review["plan"]) if review else terraform_command("deploy")
    core.run(*command, env=terraform_environment())


def terraform_environment():
    if core.WORKSPACE_SOURCE is None:
        return None
    # Keep one local backend and its lock; only the Terraform source is revision-specific.
    state = core.WORKSPACE_SOURCE / "infra" / "tailscale" / "terraform.tfstate"
    return dict(os.environ, I4_TAILSCALE_STATE_FILE=str(state))


def live_tailscale():
    # Keep the controlling terminal for sudo when the age key is root-only.
    result = core.probe(*terraform_command("status"), timeout=180, ok=(0, 2),
                        detached=not sys.stdin.isatty(), env=terraform_environment(),
                        detail_prefix="ACL validation failed:")
    return ("pending", "Terraform plan has changes") if result.returncode == 2 else ("deployed", "")
