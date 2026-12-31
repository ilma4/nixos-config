#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../.."
secrets_file=secrets/home-assistant-keenetic.yaml
if [[ -e "$secrets_file" ]]; then
  echo "$secrets_file already exists; refusing to replace it." >&2
  exit 1
fi

umask 077
tmp_dir="$(mktemp -d /dev/shm/home-assistant-keenetic.XXXXXXXX)"
trap 'rm -rf -- "$tmp_dir"' EXIT

ssh-keygen -q -t ecdsa -b 384 -N '' -C home-assistant-to-keenetic -f "$tmp_dir/id_ecdsa"
# This is a new document: sops only needs the public recipients from .sops.yaml.
python3 -c 'import json, pathlib, secrets, sys; json.dump({
    "ssh_private_key": pathlib.Path(sys.argv[1]).read_text(),
    "adapter_password": secrets.token_urlsafe(32),
}, sys.stdout)' "$tmp_dir/id_ecdsa" |
  sops encrypt --filename-override "$secrets_file" --input-type json --output-type yaml > "$tmp_dir/encrypted.yaml"

(set -o noclobber; cat "$tmp_dir/encrypted.yaml" > "$secrets_file")
echo "Public key for constants.nix:"
cat "$tmp_dir/id_ecdsa.pub"
