#!/bin/sh
# Check the Developer Certificate of Origin sign-off of every commit in a
# range: each commit needs a "Signed-off-by:" trailer with the commit
# author's e-mail address. Commits by the Dependabot and github-actions bot
# accounts (exact addresses below) are exempt; they cannot sign off. The
# exemption keys on the author e-mail, which git does not verify, so review
# still has to look at commits that claim a bot author.
#
# A merge commit without a sign-off passes only when it adds nothing of its
# own: it has two parents and its tree is exactly what "git merge-tree" makes
# of them (an "Update branch" merge, or "git merge main" without conflicts).
# Any other merge (conflict resolution, extra changes, octopus) is checked
# like a normal commit.
#
#   scripts/check-dco.sh <base> <head>     # checks base..head
#
# Exit code 0 when every commit is signed off, 1 otherwise, 2 on bad usage or
# when git cannot resolve the range (unknown commit, shallow clone). An error
# never counts as a pass.
set -eu

if [ $# -ne 2 ]; then
    echo "usage: $0 <base> <head>" >&2
    exit 2
fi

base=$1
head=$2
failed=0
checked=0

for rev in "$base" "$head"; do
    if ! git rev-parse --verify --quiet "$rev^{commit}" >/dev/null; then
        echo "error: '$rev' is not a commit in this repository (shallow clone?)" >&2
        exit 2
    fi
done
# Its own assignment, not inside the for list, so that set -e stops the
# script when rev-list fails.
if ! commits=$(git rev-list --reverse "$base..$head"); then
    echo "error: git rev-list $base..$head failed" >&2
    exit 2
fi

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# clean_merge <commit>: true when <commit> is a two-parent merge whose tree
# equals the conflict-free automatic merge of its parents.
clean_merge() {
    # Word splitting is wanted: commit, then one id per parent.
    # shellcheck disable=SC2046
    set -- $(git rev-list --parents -n 1 "$1")
    [ $# -eq 3 ] || return 1
    auto=$(git merge-tree --write-tree "$2" "$3" 2>/dev/null) || return 1
    [ "$auto" = "$(git rev-parse "$1^{tree}")" ]
}

for commit in $commits; do
    email=$(git show -s --format='%ae' "$commit")
    subject=$(git show -s --format='%s' "$commit")
    short=$(git rev-parse --short "$commit")
    case "$email" in
        "49699333+dependabot[bot]@users.noreply.github.com" | \
        "41898282+github-actions[bot]@users.noreply.github.com" | \
        "github-actions[bot]@users.noreply.github.com")
            echo "skip  $short  $subject (bot: $email)"
            continue
            ;;
    esac
    merge=0
    if git rev-parse --verify --quiet "$commit^2" >/dev/null; then
        merge=1
    fi
    checked=$((checked + 1))
    want=$(lower "<$email>")
    found=0
    signoffs=$(git show -s --format='%(trailers:key=Signed-off-by,valueonly,unfold)' "$commit")
    # Read from a here-document, not a pipe, so $found survives the loop.
    while IFS= read -r line; do
        case "$(lower "$line")" in
            *"$want"*) found=1 ;;
        esac
    done <<EOF
$signoffs
EOF
    if [ "$found" -eq 1 ]; then
        echo "ok    $short  $subject"
    elif [ "$merge" -eq 1 ] && clean_merge "$commit"; then
        echo "ok    $short  $subject (merge without changes of its own)"
    else
        if [ "$merge" -eq 1 ]; then
            echo "FAIL  $short  $subject: merge with changes of its own and no 'Signed-off-by: ... <$email>'"
        else
            echo "FAIL  $short  $subject: no 'Signed-off-by: ... <$email>'"
        fi
        failed=$((failed + 1))
    fi
done

if [ "$failed" -gt 0 ]; then
    echo
    echo "$failed of $checked commits lack a DCO sign-off matching their author."
    echo "Sign off with 'git commit -s'; to fix a branch: git rebase --signoff $base"
    echo "See CONTRIBUTING.md, \"Licensing of contributions\"."
    exit 1
fi
echo "All $checked commits are signed off."
