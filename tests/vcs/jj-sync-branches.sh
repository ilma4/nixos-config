#!/usr/bin/env bash
set -euo pipefail

script="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts" && pwd)/jj-sync-branches"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

export JJ_USER='Branch Sync Test'
export JJ_EMAIL='branch-sync@example.invalid'

"$script" -h | grep '^Usage:'
if "$script" > /dev/null 2>&1; then
    echo 'Expected a missing revision to fail' >&2
    exit 1
fi

jj git init "$work/destination"
cd "$work/destination"
jj commit -m base
jj workspace add "$work/source workspace" --name source -r @-
printf 'destination\n' > destination
jj commit -m destination
jj bookmark create destination -r @-

rev() {
    jj log --no-graph -r "$1" -T "${2:-commit_id}"
}

check_synced() {
    [[ $(rev destination) == "$(rev @-)" ]]
    [[ $(rev destination) == "$(rev 'source@-')" ]]
    [[ $(rev '@ & empty()') == "$(rev @)" ]]
    [[ $(rev 'source@ & empty()') == "$(rev 'source@')" ]]
}

# Include unsnapshotted changes in a workspace with a space in its path.
printf 'pending\n' > "$work/source workspace/pending"
"$script" source
check_synced
cmp pending "$work/source workspace/pending"

# Pick multiple commits while keeping their IDs and leaving out the empty tip.
printf 'first\n' > "$work/source workspace/first"
jj -R "$work/source workspace" commit -m first
printf 'second\n' > "$work/source workspace/second"
jj -R "$work/source workspace" commit -m second
first=$(rev 'source@--' change_id)
second=$(rev 'source@-' change_id)
"$script" 'source@'
check_synced
[[ $(rev 'destination-' change_id) == "$first" ]]
[[ $(rev destination change_id) == "$second" ]]
before=$(rev destination)
"$script" source
[[ $(rev destination) == "$before" ]]

# A source revision need not be a workspace.
jj new destination -m 'bookmark source'
printf 'bookmark\n' > bookmark
jj bookmark create topic
jj new destination
"$script" topic
[[ $(rev destination) == "$(rev topic)" ]]
[[ -f bookmark ]]

# A conflicting pick must not advance the destination bookmark.
before=$(rev destination)
jj new 'destination-' -m 'conflicting source'
printf 'different\n' > bookmark
jj bookmark create conflicting
jj new destination
if "$script" conflicting; then
    echo 'Expected a conflicting source to fail' >&2
    exit 1
fi
[[ $(rev destination) == "$before" ]]
jj undo
[[ $(rev @-) == "$before" ]]
