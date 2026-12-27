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
if [[ "$state_file" != /* || ! -s "$state_file" ]]; then
    echo "Existing Terraform state not found at $state_file. Restore the local state before running $action; see infra/tailscale/README.md." >&2
    exit 1
fi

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

"${init[@]}"
case "$action" in
    plan) exec terraform plan -input=false -state="$state_file" ;;
    status) exec terraform plan -input=false -no-color -detailed-exitcode -state="$state_file" ;;
    save-plan) exec terraform plan -input=false "${output_args[@]}" -state="$state_file" -out="$2" ;;
    apply-plan) exec terraform apply -input=false "${output_args[@]}" -state="$state_file" "$2" ;;
    deploy) exec terraform apply -input=true -auto-approve=false -state="$state_file" ;;
esac
