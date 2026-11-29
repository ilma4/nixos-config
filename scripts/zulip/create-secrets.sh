#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$repo_dir"

generate_credentials() {
    node <<'JS'
const { randomBytes } = require("node:crypto");
const names = ["postgres_password", "rabbitmq_password", "redis_password", "memcached_password", "secret_key"];
console.log(JSON.stringify(Object.fromEntries(names.map(name => [name, randomBytes(32).toString("hex")]))));
JS
}

case "${1:-}" in
    "")
        secret_file=secrets/zulip.yaml
        if [[ -f "$secret_file" ]]; then
            if grep -q '^zulip:' "$secret_file"; then
                echo "The Zulip service credentials already exist."
                exit 0
            fi
            generate_credentials | ./scripts/sops/i4-sops-sudo set --idempotent --value-stdin "$secret_file" '["zulip"]'
        else
            # Initial encryption needs only the public recipients in .sops.yaml.
            encrypted="$(mktemp "${secret_file}.XXXXXX")"
            trap 'rm -f "$encrypted"' EXIT
            generate_credentials | node -e '
                const fs = require("node:fs");
                console.log(JSON.stringify({ zulip: JSON.parse(fs.readFileSync(0, "utf8")) }));
            ' | sops encrypt --filename-override "$secret_file" --input-type json --output-type yaml /dev/stdin > "$encrypted"
            mv -n -- "$encrypted" "$secret_file"
        fi
        ;;
    webhook)
        IFS= read -rs -p 'Zulip Alertmanager webhook URL: ' webhook
        printf '\n' >&2
        encoded="$(printf '%s' "$webhook" | node -e '
            const value = require("node:fs").readFileSync(0, "utf8");
            const prefix = "https://zulip.ilma4.home.arpa/api/v1/external/alertmanager?";
            if (!value.startsWith(prefix) || /[\s"#{}]/.test(value) ||
                !new URL(value).searchParams.get("api_key")) {
                console.error("Expected an HTTPS Alertmanager integration URL for the NAS Zulip instance.");
                process.exit(1);
            }
            console.log(JSON.stringify(value));
        ')"
        printf '%s\n' "$encoded" | ./scripts/sops/i4-sops-sudo set --idempotent --value-stdin secrets/example.yaml '["zulip-alertmanager-webhook-url"]'
        ;;
    *)
        echo "Usage: $0 [webhook]" >&2
        exit 2
        ;;
esac
