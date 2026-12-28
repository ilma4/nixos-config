#!/usr/bin/env bash
set -euo pipefail

script="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts" && pwd)/jjsync"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

export JJ_USER='Sync Test'
export JJ_EMAIL='sync@example.invalid'
export JJ_CONFIG="$work/jj-config.toml"
: > "$JJ_CONFIG"

"$script" -h | grep '^Usage:'
"$script" -h | grep -q 'every mutable branch that has diverged'

jj git init "$work/repo" >/dev/null
cd "$work/repo"

rev() {
    jj log --no-graph -r "$1" -T "${2:-commit_id}"
}

change_id() {
    rev "$1" change_id
}

parent_change_id() {
    rev "$1" 'parents.map(|p| p.change_id()).join(" ")'
}

printf 'base\n' > base.txt
jj commit -m base >/dev/null
jj bookmark create base -r @-

printf 'local\n' > local.txt
jj commit -m local >/dev/null
jj bookmark create local -r @-

# A clean working copy on top of `local`, with a side branch on `base`.
jj new base -m side >/dev/null
printf 'side\n' > side.txt
jj commit -m side >/dev/null
jj bookmark create side -r @-
jj new side -m side-child >/dev/null
printf 'side-child\n' > side-child.txt
jj commit -m side-child >/dev/null
jj bookmark create side-child -r @-
jj new local >/dev/null

side_id=$(change_id side)
"$script" side
# Clean `@` is skipped: the whole subtree lands on `@-` (local), keeping
# its change IDs, and `@` stays an empty commit on local.
[[ $(parent_change_id side) == "$(change_id local)" ]]
[[ $(parent_change_id side-child) == "$side_id" ]]
[[ $(change_id side) == "$side_id" ]]
[[ $(parent_change_id @) == "$(change_id local)" ]]
[[ $(rev '@ & empty()') == "$(rev @)" ]]

# A dirty working copy becomes the base instead.
jj new base >/dev/null
jj new base -m dirty-side >/dev/null
printf 'dirty-side\n' > dirty-side.txt
jj commit -m dirty-side >/dev/null
jj bookmark create dirty-side -r @-
jj new base >/dev/null
printf 'pending\n' > pending.txt
dirty_id=$(change_id @)
[[ $(rev '@ & empty()') != "$(rev @)" ]]
"$script" -- dirty-side
[[ $(parent_change_id dirty-side) == "$dirty_id" ]]
[[ -f pending.txt ]]

# Exactly one revision is required, and it must resolve.
if "$script" side side >/dev/null 2>&1; then
    echo 'Expected two revisions to fail' >&2
    exit 1
fi
if "$script" nonexistent-rev-xyz >/dev/null 2>&1; then
    echo 'Expected an unknown revision to fail' >&2
    exit 1
fi

# Multi-worktree behaviour: the destination is always the main
# (default) worktree, however the command is invoked.
jj git init "$work/repo2" >/dev/null
cd "$work/repo2"

printf 'base\n' > base.txt
jj commit -m base >/dev/null
jj bookmark create base -r @-

printf 'main\n' > main.txt
jj commit -m main >/dev/null
jj bookmark create main-tip -r @-

jj new base -m feat1 >/dev/null
printf 'feat1\n' > feat1.txt
jj commit -m feat1 >/dev/null
jj bookmark create feat1 -r @-
jj new feat1 -m feat2 >/dev/null
printf 'feat2\n' > feat2.txt
jj commit -m feat2 >/dev/null
jj bookmark create feat2 -r @-
jj new main-tip >/dev/null

feat_root="$work/repo2-feat"
jj workspace add "$feat_root" >/dev/null
jj -R "$feat_root" new feat2 >/dev/null

# A workspace name is the last commit of its branch: the whole branch
# is rebased onto the (clean) main working copy's parent, from the
# main worktree, and the workspace is left checked out on the result.
feat1_id=$(change_id feat1)
feat2_id=$(change_id feat2)
main_tip_id=$(change_id main-tip)
"$script" repo2-feat
[[ $(parent_change_id feat1) == "$main_tip_id" ]]
[[ $(parent_change_id feat2) == "$feat1_id" ]]
[[ $(change_id feat1) == "$feat1_id" ]]
[[ $(parent_change_id 'repo2-feat@') == "$feat2_id" ]]
[[ $(parent_change_id @) == "$main_tip_id" ]]
[[ -f "$feat_root/feat1.txt" && -f "$feat_root/feat2.txt" ]]
jj -R "$feat_root" log --no-graph -r @ -T commit_id >/dev/null

# Passing the workspace as <name>@, from that workspace itself,
# snapshots its pending changes before rebasing.
jj new base -m pending1 >/dev/null
printf 'pending1\n' > pending1.txt
jj commit -m pending1 >/dev/null
jj bookmark create pending1 -r @-
jj new main-tip >/dev/null
pend_root="$work/repo2-pend"
jj workspace add "$pend_root" >/dev/null
jj -R "$pend_root" new pending1 >/dev/null
printf 'pending\n' > "$pend_root/pending.txt"
(cd "$pend_root" && "$script" repo2-pend@)
[[ $(parent_change_id pending1) == "$(change_id main-tip)" ]]
[[ $(rev 'repo2-pend@ & empty()') != "$(rev 'repo2-pend@')" ]]
[[ -f "$pend_root/pending.txt" ]]
jj -R "$pend_root" log --no-graph -r @ -T commit_id >/dev/null

# A dirty main working copy is the base even when invoked from a
# secondary worktree whose own working copy is clean.
jj new base -m dirty1 >/dev/null
printf 'dirty1\n' > dirty1.txt
jj commit -m dirty1 >/dev/null
jj bookmark create dirty1 -r @-
jj new main-tip >/dev/null
dirty_root="$work/repo2-dirty"
jj workspace add "$dirty_root" >/dev/null
jj -R "$dirty_root" new dirty1 >/dev/null
printf 'main-pending\n' > main-pending.txt
dirty_main_id=$(change_id @)
(cd "$dirty_root" && "$script" repo2-dirty)
[[ $(parent_change_id dirty1) == "$dirty_main_id" ]]
[[ -f main-pending.txt ]]
rm -- main-pending.txt
jj log --no-graph -r @ -T commit_id >/dev/null

# --onto overrides the main worktree, in both --onto <rev> and
# --onto=<rev> forms.
jj new base -m alt >/dev/null
printf 'alt\n' > alt.txt
jj commit -m alt >/dev/null
jj bookmark create alt -r @-
jj new base -m onto1 >/dev/null
printf 'onto1\n' > onto1.txt
jj commit -m onto1 >/dev/null
jj bookmark create onto1 -r @-
jj new onto1 -m onto2 >/dev/null
printf 'onto2\n' > onto2.txt
jj commit -m onto2 >/dev/null
jj bookmark create onto2 -r @-
jj new main-tip >/dev/null
"$script" --onto=alt onto1
[[ $(parent_change_id onto1) == "$(change_id alt)" ]]
"$script" --onto main-tip onto1
[[ $(parent_change_id onto1) == "$(change_id main-tip)" ]]
# An explicit --onto is verbatim: it is not skipped when clean.
"$script" --onto 'default@' onto1
[[ $(parent_change_id onto1) == "$(change_id 'default@')" ]]
[[ $(parent_change_id @) == "$(change_id main-tip)" ]]

# A first-commit revision still works when invoked from a secondary
# worktree, and that worktree is not left stale.
jj new base -m root1 >/dev/null
printf 'root1\n' > root1.txt
jj commit -m root1 >/dev/null
jj bookmark create root1 -r @-
jj new root1 -m root2 >/dev/null
printf 'root2\n' > root2.txt
jj commit -m root2 >/dev/null
jj bookmark create root2 -r @-
jj new main-tip >/dev/null
jj -R "$feat_root" new root2 >/dev/null
(cd "$feat_root" && "$script" root1)
[[ $(parent_change_id root1) == "$(change_id main-tip)" ]]
[[ $(parent_change_id root2) == "$(change_id root1)" ]]
[[ $(parent_change_id 'repo2-feat@') == "$(change_id root2)" ]]
[[ -f "$feat_root/root1.txt" && -f "$feat_root/root2.txt" ]]
jj -R "$feat_root" log --no-graph -r @ -T commit_id >/dev/null

# A leaf bookmark (last commit of a branch) is treated like a
# workspace name: ancestors not in the destination come along.
jj new base -m leaf1 >/dev/null
printf 'leaf1\n' > leaf1.txt
jj commit -m leaf1 >/dev/null
jj bookmark create leaf1 -r @-
jj new leaf1 -m leaf2 >/dev/null
printf 'leaf2\n' > leaf2.txt
jj commit -m leaf2 >/dev/null
jj bookmark create leaf2 -r @-
jj new main-tip >/dev/null
leaf1_id=$(change_id leaf1)
leaf2_id=$(change_id leaf2)
"$script" leaf2
[[ $(parent_change_id leaf1) == "$(change_id main-tip)" ]]
[[ $(parent_change_id leaf2) == "$leaf1_id" ]]
[[ $(change_id leaf2) == "$leaf2_id" ]]

# A leaf bookmark under an empty working copy still counts as a leaf:
# the workspace on top of it is moved along, not left stale.
jj new base -m wc1 >/dev/null
printf 'wc1\n' > wc1.txt
jj commit -m wc1 >/dev/null
jj bookmark create wc1 -r @-
jj new wc1 -m wc2 >/dev/null
printf 'wc2\n' > wc2.txt
jj commit -m wc2 >/dev/null
jj bookmark create wc2 -r @-
jj new main-tip >/dev/null
jj -R "$feat_root" new wc2 >/dev/null
"$script" wc2
[[ $(parent_change_id wc1) == "$(change_id main-tip)" ]]
[[ $(parent_change_id wc2) == "$(change_id wc1)" ]]
[[ $(parent_change_id 'repo2-feat@') == "$(change_id wc2)" ]]
[[ -f "$feat_root/wc1.txt" && -f "$feat_root/wc2.txt" ]]
jj -R "$feat_root" log --no-graph -r @ -T commit_id >/dev/null

# A leaf bookmark honours --onto the same way a workspace name does.
jj new base -m ol1 >/dev/null
printf 'ol1\n' > ol1.txt
jj commit -m ol1 >/dev/null
jj bookmark create ol1 -r @-
jj new ol1 -m ol2 >/dev/null
printf 'ol2\n' > ol2.txt
jj commit -m ol2 >/dev/null
jj bookmark create ol2 -r @-
jj new main-tip >/dev/null
"$script" --onto alt ol2
[[ $(parent_change_id ol1) == "$(change_id alt)" ]]
[[ $(parent_change_id ol2) == "$(change_id ol1)" ]]

# A non-leaf bookmark keeps first-commit semantics: only it and its
# descendants are rebased, earlier commits stay where they are.
jj new base -m mid1 >/dev/null
printf 'mid1\n' > mid1.txt
jj commit -m mid1 >/dev/null
jj bookmark create mid1 -r @-
jj new mid1 -m mid2 >/dev/null
printf 'mid2\n' > mid2.txt
jj commit -m mid2 >/dev/null
jj bookmark create mid2 -r @-
jj new mid2 -m mid3 >/dev/null
printf 'mid3\n' > mid3.txt
jj commit -m mid3 >/dev/null
jj bookmark create mid3 -r @-
jj new main-tip >/dev/null
"$script" mid2
[[ $(parent_change_id mid2) == "$(change_id main-tip)" ]]
[[ $(parent_change_id mid3) == "$(change_id mid2)" ]]
[[ $(parent_change_id mid1) == "$(change_id base)" ]]

# No argument syncs every divergent branch onto the main worktree:
# a bookmarked tip, an unbookmarked tip, and a workspace's branch
# (including its pending changes), preserving change IDs.
jj git init "$work/repo3" >/dev/null
cd "$work/repo3"

printf 'base\n' > base.txt
jj commit -m base >/dev/null
jj bookmark create base -r @-

printf 'main\n' > main.txt
jj commit -m main >/dev/null
jj bookmark create main-tip -r @-
jj new main-tip

jj new base -m feat1 >/dev/null
printf 'feat1\n' > feat1.txt
jj commit -m feat1 >/dev/null
jj bookmark create feat1 -r @-
jj new feat1 -m feat2 >/dev/null
printf 'feat2\n' > feat2.txt
jj commit -m feat2 >/dev/null
jj bookmark create feat2 -r @-
jj new main-tip

jj new base -m unnamed >/dev/null
printf 'unnamed\n' > unnamed.txt
jj commit -m unnamed >/dev/null
unnamed_change=$(change_id @-)
jj new main-tip

feat_root="$work/repo3-feat"
jj workspace add "$feat_root" >/dev/null
jj -R "$feat_root" new feat2 >/dev/null
printf 'pending\n' > "$feat_root/pending.txt"

feat1_id=$(change_id feat1)
feat2_id=$(change_id feat2)
main_tip_id=$(change_id main-tip)
"$script"
[[ $(parent_change_id feat1) == "$main_tip_id" ]]
[[ $(parent_change_id feat2) == "$feat1_id" ]]
[[ $(change_id feat1) == "$feat1_id" ]]
[[ $(change_id feat2) == "$feat2_id" ]]
[[ $(parent_change_id "$unnamed_change") == "$main_tip_id" ]]
[[ $(parent_change_id 'repo3-feat@') == "$feat2_id" ]]
[[ $(rev 'repo3-feat@ & empty()') != "$(rev 'repo3-feat@')" ]]
[[ -f "$feat_root/feat1.txt" && -f "$feat_root/feat2.txt" && -f "$feat_root/pending.txt" ]]
jj -R "$feat_root" log --no-graph -r @ -T commit_id >/dev/null
[[ $(parent_change_id @) == "$main_tip_id" ]]

# A second run is a no-op: everything is already based on the destination.
feat2_commit=$(rev feat2)
[[ $($script) == 'All mutable branches are already synced.' ]]
[[ $(rev feat2) == "$feat2_commit" ]]

# --onto without a revision syncs every branch onto that revision.
jj new base -m alt >/dev/null
printf 'alt\n' > alt.txt
jj commit -m alt >/dev/null
jj bookmark create alt -r @-
jj new base -m onto-src >/dev/null
printf 'onto-src\n' > onto-src.txt
jj commit -m onto-src >/dev/null
jj bookmark create onto-src -r @-
jj new main-tip
"$script" --onto alt
# main-tip is itself a divergent head here, so it moves onto alt and
# the branches based on it move with it, keeping their relative shape.
[[ $(parent_change_id main-tip) == "$(change_id alt)" ]]
[[ $(parent_change_id feat1) == "$(change_id main-tip)" ]]
[[ $(parent_change_id feat2) == "$feat1_id" ]]
[[ $(parent_change_id onto-src) == "$(change_id alt)" ]]
[[ $(parent_change_id "$unnamed_change") == "$(change_id alt)" || \
    $(parent_change_id "$unnamed_change") == "$(change_id main-tip)" ]]

if "$script" default >/dev/null 2>&1; then
    echo 'Expected syncing the main workspace onto itself to fail' >&2
    exit 1
fi
if "$script" --onto >/dev/null 2>&1; then
    echo 'Expected a missing --onto value to fail' >&2
    exit 1
fi
if "$script" --onto= >/dev/null 2>&1; then
    echo 'Expected an empty --onto value to fail' >&2
    exit 1
fi
if "$script" --bogus onto1 >/dev/null 2>&1; then
    echo 'Expected an unknown option to fail' >&2
    exit 1
fi

# Regression cases in a fresh repo.
jj git init "$work/repo4" >/dev/null
cd "$work/repo4"

make_branch() {
    local name=$1
    jj new "$2" >/dev/null
    printf '%s\n' "$name" > "$name.txt"
    jj commit -m "$name" >/dev/null
    jj bookmark create "$name" -r @-
}

make_branch base 'root()'
make_branch main-tip base
make_branch feature base
make_branch feature-child feature
jj new main-tip >/dev/null

# Empty arguments must not turn a single-revision request into bulk sync.
feature_before=$(rev feature)
for separator in '' --; do
    args=()
    [[ -z $separator ]] || args+=("$separator")
    if "$script" "${args[@]}" '' >/dev/null 2>&1; then
        echo 'Expected an explicitly empty revision to fail' >&2
        exit 1
    else
        [[ $? -eq 2 ]]
    fi
    [[ $(rev feature) == "$feature_before" ]]
done

# A compound source still selects the whole subtree, including a workspace
# with pending changes that must be snapshotted and refreshed.
feature_root="$work/repo4-feature"
jj workspace add --name feature-ws -r feature-child "$feature_root" >/dev/null
printf 'pending\n' > "$feature_root/pending.txt"
"$script" 'feature | none()'
[[ $(parent_change_id feature) == "$(change_id main-tip)" ]]
[[ $(parent_change_id feature-child) == "$(change_id feature)" ]]
[[ $(parent_change_id 'feature-ws@') == "$(change_id feature-child)" ]]
[[ -f "$feature_root/main-tip.txt" && $(cat "$feature_root/pending.txt") == pending ]]
[[ -n $(rev 'feature-ws@ ~ empty()') ]]
jj -R "$feature_root" status >/dev/null

# A compound destination resolves to main-tip before computing divergence.
make_branch bulk-src base
jj new main-tip >/dev/null
"$script" --onto 'none() | main-tip'
[[ $(parent_change_id bulk-src) == "$(change_id main-tip)" ]]

# With --onto, main still needs stale-workspace recovery before rebasing.
make_branch stale-src base
jj new main-tip >/dev/null
jj --ignore-working-copy rebase -r @ -o base
"$script" --onto main-tip stale-src
[[ $(parent_change_id stale-src) == "$(change_id main-tip)" ]]
jj status >/dev/null

# A clean merge working copy is retained as a single destination.
make_branch merge-side base
jj new main-tip merge-side >/dev/null
[[ $(rev @ 'empty && parents.len() == 2') == true ]]
merge_id=$(change_id @)
"$script" stale-src
[[ $(parent_change_id stale-src) == "$merge_id" ]]
[[ $(change_id @) == "$merge_id" ]]

# Concurrent edits can create two heads with the same change ID. Both
# versions should move, without resolving that ambiguous change ID.
jj new base -m shared >/dev/null
printf 'shared\n' > shared.txt
shared_id=$(change_id @)
shared_op=$(jj op log --limit 1 --no-graph -T id)
jj describe -m version-1 >/dev/null
jj --at-op "$shared_op" describe -r "$shared_id" -m version-2 >/dev/null
jj workspace update-stale >/dev/null
jj new main-tip >/dev/null
"$script"
for version in version-1 version-2; do
    version_rev="subject(\"$version\") & divergent()"
    [[ $(change_id "$version_rev") == "$shared_id" ]]
    [[ $(parent_change_id "$version_rev") == "$(change_id main-tip)" ]]
done

# Protect both an independent head and the shared prefix of two local branches.
jj git init "$work/repo5" >/dev/null
cd "$work/repo5"
make_branch base 'root()'
make_branch main-tip base
make_branch protected-tip base
make_branch protected-prefix base
make_branch bulk-local protected-prefix
make_branch explicit-local protected-prefix
jj new main-tip >/dev/null
cat > "$JJ_CONFIG" <<'EOF'
[revset-aliases]
"immutable_heads()" = "protected-tip | protected-prefix"
EOF
protected_tip=$(rev protected-tip)
protected_prefix=$(rev protected-prefix)

# Reject direct requests in both leaf-bookmark and first-commit modes.
for protected in protected-tip protected-prefix; do
    if error=$("$script" "$protected" 2>&1); then
        echo "Expected syncing $protected to fail" >&2
        exit 1
    fi
    [[ $error == *"revision '$protected' is immutable and cannot be rebased"* ]]
done

# A mutable leaf only moves the mutable part of its branch.
"$script" explicit-local
[[ $(parent_change_id explicit-local) == "$(change_id main-tip)" ]]
[[ $(parent_change_id bulk-local) == "$(change_id protected-prefix)" ]]

# Bulk mode moves remaining mutable work without touching either protected commit.
"$script"
[[ $(parent_change_id bulk-local) == "$(change_id main-tip)" ]]
[[ $(rev protected-tip) == "$protected_tip" ]]
[[ $(rev protected-prefix) == "$protected_prefix" ]]
[[ $($script) == 'All mutable branches are already synced.' ]]

# An immutable commit remains a valid destination.
make_branch onto-local base
"$script" --onto protected-tip onto-local
[[ $(parent_change_id onto-local) == "$(change_id protected-tip)" ]]
[[ $(rev protected-tip) == "$protected_tip" ]]
