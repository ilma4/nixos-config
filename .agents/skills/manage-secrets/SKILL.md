---
name: manage-secrets
description: Manage SOPS secrets in this repository. Use when referencing, checking, adding, rotating, or removing sops-nix secrets or writing create-secrets.sh scripts.
---

# Manage SOPS secrets

Run commands from the repository root.

1. Trace the consumer's `sopsFile` or `sops.defaultSopsFile` and key path. Check whether the full path exists in the encrypted YAML without printing values. Reuse existing secrets unless rotation was requested.
2. For missing keys, write or extend a service-specific `create-secrets.sh`. Start Bash scripts with `set -euo pipefail` after the shebang. Check each key before writing so reruns never overwrite existing credentials. See `scripts/nix-builder/create-secrets.sh` for an example.
3. Generate values at runtime or read them silently. Pipe JSON-encoded values to the repository wrapper, keeping plaintext out of command arguments, logs, and version control:

   ```bash
   printf '%s' "$token" | python3 -c 'import json, sys; json.dump(sys.stdin.read(), sys.stdout)' \
     | ./scripts/sops/i4-sops-sudo set --value-stdin "$secrets_file" '["service"]["token"]'
   ```

4. Before removing a key, check for remaining consumers. Remove only the intended path:

   ```bash
   ./scripts/sops/i4-sops-sudo unset --idempotent "$secrets_file" '["service"]["token"]'
   ```

Validate scripts with `bash -n`. After a change, verify key presence or absence without exposing values. If sudo or age key access is unavailable, give the user the exact command to run and identify what remains unverified.
