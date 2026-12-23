#!/usr/bin/env bash
set -euo pipefail

# Create the NAS /srv (nas-server) Hetzner backup secrets:
#   - ECDSA P-384 SSH keypair, stored as
#     backup_ssh/nas_to_hetzer_storage_nas_server/{private_key,public_key}
#   - Restic password for the append-only /home/nas-server repo, stored as
#     restic_password/nas_server_hetzner
#
# The key is used only by the nas i4.backup hetzner remote, whose
# authorized_keys entry (constants.nix: protected-ssh-keys.hetzner-keys)
# runs `rclone serve restic --stdio --append-only /home/nas-server`.
# Run this once, then paste the printed public key into
# constants.nix:nasToHetznerStorageNasServerPublicKey, rebuild the nas
# configuration, and deploy the key with:
#   ./utils/deploy-all.py hetzner-keys
# Do not run this again: it refuses to overwrite existing secrets.

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$repo_dir"

secrets_file=secrets/example.yaml
sops=./scripts/sops/i4-sops-sudo

if grep -q 'nas_server_hetzner:' "$secrets_file" || grep -q 'nas_to_hetzer_storage_nas_server:' "$secrets_file"; then
  echo "nas-server Hetzner secrets already exist; refusing to replace them." >&2
  exit 1
fi

if ! "$sops" decrypt "$secrets_file" >/dev/null; then
  echo "Restore an age identity authorized for $secrets_file, or set SOPS_AGE_KEY_FILE to its path. Then rerun this script." >&2
  exit 1
fi

command -v ssh-keygen >/dev/null
command -v python3 >/dev/null
umask 077

tmp_dir="$(mktemp -d /dev/shm/nas-server-hetzner-backup.XXXXXXXX)"
trap 'rm -rf -- "$tmp_dir"' EXIT

# Generate everything before storing any secret, so a failure here
# leaves no partial state behind.
ssh-keygen -q -t ecdsa -b 384 -N '' -C nas-to-hetzer-storage-nas-server -f "$tmp_dir/id_ecdsa"
password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
[[ -n "$password" ]] || { echo "Generated an empty password." >&2; exit 1; }

store_value() {
  local key=$1 source=$2
  python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))' < "$source" \
    | "$sops" set --value-stdin "$secrets_file" "$key"
}

store_value '["backup_ssh"]["nas_to_hetzer_storage_nas_server"]["private_key"]' "$tmp_dir/id_ecdsa"
store_value '["backup_ssh"]["nas_to_hetzer_storage_nas_server"]["public_key"]' "$tmp_dir/id_ecdsa.pub"
printf '%s' "$password" \
  | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))' \
  | "$sops" set --value-stdin "$secrets_file" '["restic_password"]["nas_server_hetzner"]'
unset password

echo "Secrets stored in $secrets_file."
echo "Paste this public key into constants.nix:nasToHetznerStorageNasServerPublicKey:"
cat "$tmp_dir/id_ecdsa.pub"
