#!/usr/bin/env bash
set -euo pipefail

script="${1:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../scripts" && pwd)/i4-update-host.sh}"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
export work

mkdir "$work/bin" "$work/checkout"
cd "$work/checkout"
printf '{ outputs = { self }: {}; }\n' > flake.nix
printf '/ignored\n' > .gitignore
git init -q
git add flake.nix .gitignore
cp .git/index "$work/original-index"
touch new-file ignored

for command in ping ssh; do
    printf '#!/usr/bin/env bash\nset -euo pipefail\nexit 1\n' > "$work/bin/$command"
done
cat > "$work/bin/nix" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

[[ "$*" == 'shell nixpkgs#nixos-rebuild-ng --command nixos-rebuild switch '* ]]
for args in '--target-host ilma4@remote' '--build-host ilma4@remote' --sudo --ask-sudo-password --show-trace; do
    [[ " $* " == *" $args "* ]]
done
while [[ "$1" != --flake ]]; do shift; done
if [[ -n ${expectedRef:-} ]]; then
    [[ "$2" == "$expectedRef" ]]
else
    [[ "$2" == git+file:///*#nas ]]
    snapshot="${2#git+file://}"
    snapshot="${snapshot%#*}"
    printf '%s\n' "$snapshot" > "$work/snapshot"
    git -C "$snapshot" ls-files --error-unmatch new-file >/dev/null
    [[ ! -e "$snapshot/ignored" ]]
fi
EOF
chmod +x "$work/bin/"*
export PATH="$work/bin:$PATH"
unset USE_BITWARDEN I4_REBUILD_WITH_SNAPSHOT

for ref in .#nas '#nas' "$PWD#nas" "path:$PWD#nas"; do
    bash "$script" "$ref" remote --show-trace
    [[ ! -e $(cat "$work/snapshot") ]]
done
cmp .git/index "$work/original-index"

for ref in 'github:example/config#nas' 'nixpkgs#nas' "path:$PWD?narHash=example#nas"; do
    expectedRef="$ref" bash "$script" "$ref" remote --show-trace
done
