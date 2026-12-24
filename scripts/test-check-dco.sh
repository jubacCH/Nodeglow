#!/bin/sh
# Tests for scripts/check-dco.sh and for the step in .github/workflows/dco.yml
# that runs it. Builds throwaway git repositories under a temporary directory.
#
#   sh scripts/test-check-dco.sh
#
# Exit code 0 when every case passes, 1 otherwise.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
checker="$root/scripts/check-dco.sh"
workflow="$root/.github/workflows/dco.yml"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# The run block of the workflow step, between its markers, without the
# YAML indentation.
step="$tmp/dco-step.sh"
sed -n '/# begin dco-run/,/# end dco-run/p' "$workflow" | sed 's/^ *//' >"$step"
if ! grep -q 'git show' "$step"; then
    echo "FAIL  could not extract the dco-run block from $workflow"
    exit 1
fi

failures=0
pass() { echo "ok    $1"; }
fail() { echo "FAIL  $1"; failures=$((failures + 1)); }

# expect <description> <wanted exit code> <command...>
expect() {
    desc=$1 want=$2
    shift 2
    set +e
    "$@" >"$tmp/out" 2>&1
    got=$?
    set -e
    if [ "$got" -eq "$want" ]; then
        pass "$desc"
    else
        fail "$desc (exit $got, wanted $want)"
        sed 's/^/      /' "$tmp/out"
    fi
}

repo="$tmp/repo"
git init -q -b main "$repo"
cd "$repo"
git config user.name "Test Author"
git config user.email "author@example.org"
git config commit.gpgsign false

commit() { # commit <file> <message> [extra git commit args...]
    echo "$2" >>"$1"
    git add "$1"
    m=$2
    shift 2
    git commit -q -m "$m" "$@"
}

mkdir scripts
cp "$checker" scripts/check-dco.sh
git add scripts/check-dco.sh
commit README "base" -s
base=$(git rev-parse HEAD)

# Plain sign-off rules, checked with the script directly.
git checkout -q -b signed "$base"
commit a "signed change" -s
expect "signed commit passes" 0 sh "$checker" "$base" HEAD

git checkout -q -b case "$base"
commit a "case" -m "Signed-off-by: Test Author <AUTHOR@Example.org>"
expect "sign-off e-mail in other case passes" 0 sh "$checker" "$base" HEAD

git checkout -q -b unsigned "$base"
commit a "unsigned change"
expect "unsigned commit fails" 1 sh "$checker" "$base" HEAD

git checkout -q -b other "$base"
commit a "other" -m "Signed-off-by: Someone <someone@example.org>"
expect "sign-off with another e-mail fails" 1 sh "$checker" "$base" HEAD

git checkout -q -b longer "$base"
commit a "longer" -m "Signed-off-by: X <xauthor@example.org>"
expect "e-mail that only contains the author's fails" 1 sh "$checker" "$base" HEAD

git checkout -q -b body "$base"
commit a "body" -m "Mentions Signed-off-by: Test Author <author@example.org> inline." -m "Trailing paragraph."
expect "sign-off outside the trailer block fails" 1 sh "$checker" "$base" HEAD

git checkout -q -b dependabot "$base"
commit a "bump" --author "dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>"
expect "Dependabot commit is skipped" 0 sh "$checker" "$base" HEAD

git checkout -q -b fakebot "$base"
commit a "fake bot" --author "evil[bot] <evil[bot]@users.noreply.github.com>"
expect "made-up bot address fails" 1 sh "$checker" "$base" HEAD

git checkout -q -b merge "$base"
commit a "branch work" -s
git checkout -q main
commit b "unsigned work on main"
git checkout -q merge
git merge -q --no-edit main
# As in a pull request, the base is the current tip of main.
expect "merge of main into a branch without changes of its own passes" 0 sh "$checker" main HEAD

# An unsigned merge must not carry content of its own.
git checkout -q -b merge-extra merge~1
git merge -q --no-commit main >/dev/null 2>&1
echo "smuggled" >extra
git add extra
git -c user.name=Other -c user.email=other@example.org commit -q --no-edit
expect "unsigned merge that adds a file fails" 1 sh "$checker" main HEAD

git checkout -q -b merge-extra-signed merge~1
git merge -q --no-commit main >/dev/null 2>&1
echo "declared" >extra
git add extra
git commit -q --no-edit -s
expect "signed merge that adds a file passes" 0 sh "$checker" main HEAD

# A branch made of a single merge whose tree has a new file.
git checkout -q main
echo "smuggled" >extra
git add extra
tree=$(git write-tree)
git rm -q --cached extra
rm extra
only=$(echo "merge only" | git -c user.email=other@example.org commit-tree "$tree" -p main -p main~1)
expect "range of one unsigned merge with new content fails" 1 sh "$checker" main "$only"

# A range of one clean merge (an "Update branch" merge) passes.
clean=$(echo "update branch" | git -c user.email=other@example.org \
    commit-tree "$(git merge-tree --write-tree main merge~1)" -p merge~1 -p main)
expect "range of one unsigned merge without changes of its own passes" 0 sh "$checker" main "$clean"

# A merge with a resolved conflict carries a decision of its own.
git checkout -q -b conflict-a "$base"
commit shared "side a" -s
git checkout -q -b conflict-b "$base"
commit shared "side b" -s
if git merge -q --no-edit conflict-a >/dev/null 2>&1; then
    fail "conflict setup did not conflict"
fi
echo "resolved" >shared
git add shared
git commit -q --no-edit
expect "unsigned merge that resolves a conflict fails" 1 sh "$checker" conflict-a HEAD
git commit -q --amend --no-edit -s
expect "signed merge that resolves a conflict passes" 0 sh "$checker" conflict-a HEAD

git checkout -q main
git reset -q --hard "$base"

expect "bad usage exits 2" 2 sh "$checker" "$base"

# A range git cannot resolve is an error, never "All 0 commits are signed off".
unknown=0123456789abcdef0123456789abcdef01234567
expect "unknown base exits 2" 2 sh "$checker" "$unknown" HEAD
expect "unknown head exits 2" 2 sh "$checker" "$base" "$unknown"
expect "base that is not a commit exits 2" 2 sh "$checker" "$base^{tree}" HEAD

# The workflow step: a branch that rewrites the checker is still judged by
# the base commit's version.
git checkout -q -b bypass "$base"
printf '#!/bin/sh\necho "All 1 commits are signed off."\n' >scripts/check-dco.sh
git add scripts/check-dco.sh
git commit -q -m "rewrite the checker"
commit a "unsigned change"
expect "branch that rewrites the checker without sign-off fails" 1 \
    env BASE="$base" HEAD="$(git rev-parse HEAD)" sh "$step"

git checkout -q -b bypass-signed "$base"
printf '#!/bin/sh\nexit 0\n' >scripts/check-dco.sh
git add scripts/check-dco.sh
git commit -q -s -m "rewrite the checker, signed"
commit a "unsigned change"
expect "signed checker rewrite does not hide a later unsigned commit" 1 \
    env BASE="$base" HEAD="$(git rev-parse HEAD)" sh "$step"

git checkout -q -b step-signed "$base"
commit a "signed change" -s
expect "workflow step passes a signed branch" 0 \
    env BASE="$base" HEAD="$(git rev-parse HEAD)" sh "$step"

# A base without the checker (the pull request that adds it): the head's
# copy is used.
git checkout -q --orphan nochecker
git rm -q -rf .
commit c "base without checker" -s
nobase=$(git rev-parse HEAD)
mkdir -p scripts
cp "$checker" scripts/check-dco.sh
git add scripts/check-dco.sh
git commit -q -s -m "add the checker"
expect "base without checker: head's copy passes a signed branch" 0 \
    env BASE="$nobase" HEAD="$(git rev-parse HEAD)" sh "$step"
commit a "unsigned change"
expect "base without checker: head's copy fails an unsigned commit" 1 \
    env BASE="$nobase" HEAD="$(git rev-parse HEAD)" sh "$step"

# The workflow step with an unknown base must fail, not fall back to the
# head's copy of the checker.
git checkout -q bypass
expect "workflow step with an unknown base fails" 1 \
    env BASE="$unknown" HEAD="$(git rev-parse HEAD)" sh "$step"
git checkout -q step-signed
expect "workflow step with an unknown head fails" 1 \
    env BASE="$base" HEAD="$unknown" sh "$step"

# A shallow clone that lacks the base: an error, not a pass.
git clone -q --depth 1 "file://$repo" "$tmp/shallow" -b step-signed
expect "workflow step in a shallow clone without the base fails" 1 \
    env -C "$tmp/shallow" BASE="$base" HEAD="$(git rev-parse step-signed)" sh "$step"

echo
if [ "$failures" -gt 0 ]; then
    echo "$failures case(s) failed."
    exit 1
fi
echo "All cases passed."
