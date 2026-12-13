#!/usr/bin/env bash
set -euo pipefail

# Read the Alertmanager Matrix access token from stdin, not an argument.
cd "$(dirname "${BASH_SOURCE[0]}")/../../.."
secret=secrets/alertmanager-matrix.yaml
if [[ ! -e "$secret" ]]; then
  tmp=$(mktemp "$secret.XXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  printf 'alertmanager_matrix:\n  token: ""\n' |
    sops encrypt --input-type yaml --output-type yaml --filename-override "$secret" /dev/stdin > "$tmp"
  mv -- "$tmp" "$secret"
fi
jq -eRs 'rtrimstr("\n") | select(length > 0)' |
  ./scripts/sops/i4-sops-sudo set --value-stdin "$secret" '["alertmanager_matrix"]["token"]'
