#!/usr/bin/env bash
set -euo pipefail
set +x

usage() {
    echo "Usage: $0 validate|plan|status|deploy or $0 save-plan|apply-plan /absolute/plan"
}

case "${1-}" in
    -h|--help) usage; exit 0 ;;
    validate|plan|status|deploy) [[ $# -eq 1 ]] || { usage >&2; exit 2; }; action=$1 ;;
    save-plan|apply-plan) [[ $# -eq 2 && $2 = /* ]] || { usage >&2; exit 2; }; action=$1 ;;
    *) usage >&2; exit 2 ;;
esac

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
repo_dir="$(cd -- "$project_dir/../.." && pwd -P)"
cd "$project_dir"
umask 077

if ! command -v terraform >/dev/null 2>&1; then
    echo "Terraform not found. From the repo root, run: nix develop .#tailscale-terraform" >&2
    exit 1
fi

output_args=()
if [[ "${I4_DEPLOY_NON_INTERACTIVE:-}" == 1 ]]; then
    output_args+=(-no-color)
fi
init=(terraform init -input=false -lockfile=readonly "${output_args[@]}")
if [[ "$action" == validate ]]; then
    terraform fmt -check
    "${init[@]}" -backend=false
    exec terraform validate
fi

state_file="${I4_TAILSCALE_STATE_FILE:-$project_dir/terraform.tfstate}"
if [[ "$state_file" != /* ]]; then
    echo "Terraform state path must be absolute: $state_file" >&2
    exit 1
fi
if [[ -e "$state_file" || -L "$state_file" ]]; then
    if [[ ! -f "$state_file" || ! -s "$state_file" ]]; then
        echo "Terraform state is empty or unusable at $state_file. Restore it or move it aside before retrying." >&2
        exit 1
    fi
elif [[ "$action" == apply-plan ]]; then
    echo "Terraform state is missing at $state_file. Restore it or generate a new plan before applying." >&2
    exit 1
fi

bootstrap_state() (
    # Stage beside the real state so a failed import never leaves partial state,
    # and publish without overwriting state created by another process.
    echo "Rebuilding missing Terraform state from the existing tailnet: $state_file" >&2
    tmp="$(mktemp -d "${state_file}.bootstrap.XXXXXXXX")"
    trap 'rm -rf -- "$tmp"' EXIT
    staged="$tmp/terraform.tfstate"
    # Keep the temporary backend configuration out of the checkout's .terraform.
    export TF_DATA_DIR="$tmp/.terraform"
    "${init[@]}" -backend-config="path=$staged"

    # Resolve the same stable node ID the route resource uses in normal plans.
    # Terraform records data read during planning under prior_state.
    terraform plan -input=false -no-color \
        -target=data.tailscale_device.nas -out="$tmp/nas.plan" >/dev/null
    nas_id="$(terraform show -json "$tmp/nas.plan" | python3 -c '
import json, sys
resources = json.load(sys.stdin).get("prior_state", {}).get("values", {}).get("root_module", {}).get("resources", [])
node_id = next((r["values"].get("node_id") for r in resources
                if r["address"] == "data.tailscale_device.nas"), None)
if not isinstance(node_id, str) or not node_id.strip():
    sys.exit("Error: Terraform could not resolve the NAS node ID.")
print(node_id)
')"

    adopt=(terraform import -input=false -no-color)
    "${adopt[@]}" tailscale_acl.policy acl
    "${adopt[@]}" tailscale_tailnet_settings.settings tailnet_settings
    "${adopt[@]}" tailscale_dns_preferences.dns dns_preferences
    "${adopt[@]}" tailscale_dns_search_paths.search dns_search_paths
    "${adopt[@]}" tailscale_device_subnet_routes.nas "$nas_id"

    # Adopt existing split DNS even if the desired count is zero, so the real
    # plan still enforces prevent_destroy. The provider imports a missing domain
    # as an empty nameserver set; discard that placeholder from staged state.
    split='tailscale_dns_split_nameservers.home[0]'
    "${adopt[@]}" -var=home_dns_enabled=true "$split" ilma4.home.arpa
    nameserver_count="$(terraform show -json "$staged" | python3 -c '
import json, sys
resources = json.load(sys.stdin)["values"]["root_module"]["resources"]
print(len(next(r["values"]["nameservers"] for r in resources if r["address"] == sys.argv[1])))
' "$split")"
    if [[ "$nameserver_count" == 0 ]]; then
        terraform state rm "$split"
    fi

    python3 - "$staged" "$state_file" <<'PY'
import os, sys
try:
    os.link(sys.argv[1], sys.argv[2])
except FileExistsError:
    sys.exit("Error: Terraform state appeared during recovery. No state was replaced; retry the command.")
PY
)

secrets_file="$repo_dir/secrets/example.yaml"
age_key="${SOPS_AGE_KEY_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/sops/age/keys.txt}"
if [[ -f "$age_key" && -r "$age_key" ]]; then
    decrypt=(env "SOPS_AGE_KEY_FILE=$age_key" sops decrypt)
else
    decrypt=("$repo_dir/scripts/sops/i4-sops-sudo" decrypt)
fi
if ! grep -q '^tailscale-terraform:' "$secrets_file"; then
    echo "Tailscale Terraform credentials are missing. From the repo root, run: ./scripts/tailscale-terraform/create-secrets.sh" >&2
    exit 1
fi

client_id="$("${decrypt[@]}" --extract '["tailscale-terraform"]["client_id"]' "$secrets_file")"
client_secret="$("${decrypt[@]}" --extract '["tailscale-terraform"]["client_secret"]' "$secrets_file")"
if [[ -z "$client_id" || -z "$client_secret" ]]; then
    echo "Tailscale Terraform credentials are incomplete. Rerun create-secrets.sh." >&2
    exit 1
fi

# Use the repository's OAuth credentials, not another Tailscale login in the shell.
unset TAILSCALE_API_KEY TAILSCALE_IDENTITY_TOKEN TAILSCALE_AUDIENCE
export TAILSCALE_OAUTH_CLIENT_ID="$client_id" TAILSCALE_OAUTH_CLIENT_SECRET="$client_secret"

if [[ "$action" != apply-plan && ! -e "$state_file" ]]; then
    bootstrap_state
fi
# Terraform compares backend paths as strings. Migrating from the default
# to its absolute spelling clears the same file after copying it.
if [[ "$state_file" -ef terraform.tfstate ]]; then
    state_file=terraform.tfstate
fi
"${init[@]}" -reconfigure -backend-config="path=$state_file"
case "$action" in
    plan) exec terraform plan -input=false ;;
    status) exec terraform plan -input=false -no-color -detailed-exitcode ;;
    save-plan) exec terraform plan -input=false "${output_args[@]}" -out="$2" ;;
    apply-plan) exec terraform apply -input=false "${output_args[@]}" "$2" ;;
    deploy) exec terraform apply -input=true -auto-approve=false ;;
esac
