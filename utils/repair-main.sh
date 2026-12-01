#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: repair-main.sh [--apply | --push] [--replace-email OLD NEW] [OLDEST]

Preview an SSH signature repair on main. OLDEST defaults to main; the
selected commit and all its descendants on main will be re-signed.
--replace-email changes matching author and committer emails in that range.
JJ refreshes committer metadata and may rebase local descendants.
--apply rewrites locally; --push also replaces the published origin/main.
Neither option deploys. Run the preview first when repairing older history.
EOF
}

die() { printf '%s\n' "$*" >&2; exit 1; }

mode=preview
old_email=
new_email=
oldest=
while (($#)); do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --apply|--push)
            [[ "$mode" == preview ]] || die 'Choose either --apply or --push.'
            mode=${1#--}
            shift ;;
        --replace-email)
            [[ $# -ge 3 && -z "$old_email" ]] || die 'Expected --replace-email OLD NEW.'
            old_email=$2 new_email=$3
            email_pattern='^[[:alnum:]._%+-]+@[[:alnum:].-]+$'
            [[ "$old_email" =~ $email_pattern && "$new_email" =~ $email_pattern && "$old_email" != "$new_email" ]] ||
                die 'Expected two distinct email addresses.'
            shift 3 ;;
        -*) die "Unknown option: $1" ;;
        *)
            [[ -z "$oldest" ]] || die 'Expected at most one OLDEST revision.'
            oldest=$1
            shift ;;
    esac
done

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
jj_log() { jj log --no-graph --color never "$@"; }
commit_id() { jj_log -r "$1" -T commit_id; }

tip=$(commit_id 'exactly(main, 1)')
[[ "$tip" == "$(commit_id 'exactly(@-, 1)')" && -n "$(commit_id '@ & empty()')" ]] ||
    die 'Start with an empty working-copy commit directly on main.'
[[ -z "$(jj_log -r @ -T description)" ]] || die 'The working-copy commit must have no description.'

start=$(commit_id "exactly((${oldest:-main}) & ::main & ~root(), 1)")
base=$(commit_id "exactly(parents($start), 1)")
range="$base..main"
[[ -z "$(commit_id "($range) & (merges() | conflicts())")" ]] ||
    die 'The repair range must be linear and conflict-free.'
[[ "$(jj config get signing.backend)" == ssh ]] || die 'Configure JJ SSH signing first.'

authors='none()'
committers='none()'
if [[ -n "$old_email" ]]; then
    authors="author_email(exact:\"$old_email\")"
    committers="committer_email(exact:\"$old_email\")"
fi

printf 'Commits to re-sign on main:\n'
jj_log -r "$range" -T 'commit_id.short() ++ " " ++ description.first_line() ++ "\n"'
if [[ -n "$old_email" ]]; then
    printf '\nEmail matches (%s -> %s):\n' "$old_email" "$new_email"
    jj_log -r "($range) & ($authors | $committers)" \
        -T 'commit_id.short() ++ " author=" ++ author.email() ++ " committer=" ++ committer.email() ++ "\n"'
fi
[[ "$mode" != preview ]] || exit 0

if [[ "$mode" == push ]]; then
    jj git fetch --remote origin --branch main
    remote_tip=$(commit_id 'exactly(main@origin, 1)')
    [[ "$tip" == "$(commit_id 'exactly(main, 1)')" ]] || die 'main changed during fetch; run the preview again.'
    [[ "$(jj_log -r "$tip" -T change_id)" == "$(jj_log -r "$remote_tip" -T change_id)" &&
        -z "$(jj diff --summary --from "$remote_tip" --to "$tip")" ]] ||
        die 'Local main and origin/main must represent the same change with identical content.'
fi

printf '\nPre-repair JJ operation: %s\n' "$(jj op log --no-graph --limit 1 -T id)"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

# Snapshot each commit's tree and full message, newest first. Git is only
# used to read the underlying Git objects, not to rewrite refs or commits.
manifest() {
    local git_range="$base..$1"
    if [[ "$base" == "$(commit_id 'root()')" ]]; then
        git_range=$1
    fi
    git log -z --format='%T%x00%B' "$git_range"
}
manifest "$tip" > "$tmp/before"

if [[ -n "$old_email" ]]; then
    export JJ_EMAIL="$new_email"
    # Work newest first, so rewriting a parent cannot invalidate a pending ID.
    jj_log -r "($range) & ($authors | $committers)" \
        -T 'commit_id ++ "\t" ++ author.email() ++ "\t" ++ author.name() ++ "\n"' > "$tmp/matches"
    while IFS=$'\t' read -r revision email name; do
        if [[ "$email" == "$old_email" ]]; then
            jj metaedit --ignore-immutable -r "$revision" --author "$name <$new_email>"
        else
            jj metaedit --ignore-immutable -r "$revision" --force-rewrite
        fi
    done < "$tmp/matches"
fi

jj sign --ignore-immutable -r "$range"
repaired=$(commit_id 'exactly(main, 1)')
manifest "$repaired" > "$tmp/after"
cmp -s "$tmp/before" "$tmp/after" || die 'Commit contents or messages changed; not pushing.'
[[ -z "$(commit_id "($range) & ($authors | $committers)")" ]] || die 'Old email still present in the repair range.'
[[ -z "$(jj_log -r "$range" -T 'if(signature.status() != "good", commit_id ++ "\n")')" ]] ||
    die 'Not all repaired commits have good signatures.'

# Check the actual Git header, just as modules/deploy.nix does.
git cat-file commit "$repaired" | awk '
    /^gpgsig -----BEGIN SSH SIGNATURE-----$/ && !body { found = 1 }
    /^$/ { body = 1 }
    END { exit !found }
' || die 'The repaired tip has no Git SSH signature.'

if [[ "$mode" == push ]]; then
    # Push the exact object verified above, without JJ auto-signing it again.
    [[ "$repaired" == "$(commit_id 'exactly(main, 1)')" &&
        "$remote_tip" == "$(commit_id 'exactly(main@origin, 1)')" ]] ||
        die 'A bookmark changed during the repair; not pushing.'
    jj git push --remote origin --bookmark main --config 'revsets.git-sign-on-push="none()"'
    remote_refs=$(git ls-remote origin HEAD refs/heads/main)
    printf '%s\n' "$remote_refs" | awk -v sha="$repaired" '
        $1 == sha && $2 == "HEAD" { head = 1 }
        $1 == sha && $2 == "refs/heads/main" { main = 1 }
        END { exit !(head && main) }
    ' || die 'Push completed, but remote HEAD and main do not both point to the verified commit.'
    printf 'Verified origin/main at %s. No deployment run.\n' "$repaired"
else
    printf 'Verified local main at %s. Nothing was pushed.\n' "$repaired"
fi
