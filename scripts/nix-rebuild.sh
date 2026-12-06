#!/usr/bin/env bash
set -euo pipefail

source_dir="$(CDPATH= cd -- "${1:?Missing flake source directory}" && pwd -P)"
flake_output="${2:?Missing flake output name}"
shift 2

# Never reuse the caller's index or object database, even from a Git hook.
for name in $(git rev-parse --local-env-vars); do
    unset "$name"
done

# The private parent stays mode 0700 even if rsync preserves source permissions.
temp_dir="$(mktemp -d /tmp/nix-rebuild.XXXXXXXXXX)"
# Nix refuses flake paths that contain a symlink. On macOS /tmp is a symlink to
# /private/tmp, so canonicalize the directory before building the flake reference.
temp_dir="$(CDPATH= cd -- "$temp_dir" && pwd -P)"
trap 'rm -rf -- "$temp_dir"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
snapshot="$temp_dir/source"
mkdir -- "$snapshot"

(
    export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
    git_dir="$temp_dir/filter.git"
    git init --bare --quiet --template= "$git_dir"

    # Use an empty index to apply Git's .gitignore rules to every file, even
    # previously tracked files. This also works for sources without .git.
    # Git lists embedded repositories as directory entries; skip those rather
    # than copying unfiltered contents or staging them as submodules.
    git --git-dir="$git_dir" --work-tree="$source_dir" ls-files \
        --others --exclude-per-directory=.gitignore --exclude='/.git' --exclude='/.jj' -z |
        while IFS= read -r -d '' file; do
            if [[ "$file" != */ ]]; then
                printf '%s\0' "$file"
            fi
        done |
        rsync -lp --chmod=Du+rwx --from0 --files-from=- -- "$source_dir/" "$snapshot/"
)

# The snapshot is already filtered; no Git repository is needed for Nix to read it.
"$@" --flake "path:$snapshot#$flake_output"
