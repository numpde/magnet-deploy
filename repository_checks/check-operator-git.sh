#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly helper="$repo_root/scripts/operator-git.sh"
[[ -f "$helper" && ! -L "$helper" ]] ||
    fail "expected a regular non-symlink operator Git helper: $helper"
# shellcheck source=scripts/operator-git.sh
source "$helper"

work="$(mktemp -d)"
cleanup() { rm -rf -- "$work"; }
trap cleanup EXIT

readonly checkout="$work/sibling checkout"
git -c init.defaultBranch=main init -q "$checkout"
printf '%s\n' fixture > "$checkout/fixture.txt"
git -C "$checkout" add fixture.txt
git -C "$checkout" \
    -c user.name='Magnet check' \
    -c user.email='magnet-check@example.invalid' \
    commit -qm 'fixture commit'
readonly present_revision="$(git -C "$checkout" rev-parse HEAD)"
readonly missing_revision=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa

# A locally available pin is silent and requires no remote.
require_pinned_git_revision fixture "$checkout" "$present_revision" origin main \
    2> "$work/present.err" || fail 'available pinned revision was rejected'
[[ ! -s "$work/present.err" ]] ||
    fail 'available pinned revision emitted an operator diagnostic'

git -C "$checkout" remote add origin https://example.invalid/numpde/fixture.git
set +e
require_pinned_git_revision nmr-api-v1 "$checkout" "$missing_revision" origin main \
    > "$work/missing.out" 2> "$work/missing.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "missing pinned revision returned status $status"
[[ ! -s "$work/missing.out" ]] || fail 'missing pinned revision wrote stdout'
grep -Fqx 'Pinned nmr-api-v1 revision is not available in the selected checkout.' \
    "$work/missing.err" || fail 'missing revision did not identify the failed precondition'
grep -Fqx 'This operation is intentionally networkless and will not fetch sibling repositories automatically.' \
    "$work/missing.err" || fail 'missing revision did not explain network posture'
printf -v quoted_checkout '%q' "$checkout"
grep -Fqx "  git -C $quoted_checkout fetch origin main" "$work/missing.err" ||
    fail 'missing revision did not print the copy-pasteable fetch command'
if grep -Fq 'fatal:' "$work/missing.err"; then
    fail 'missing revision leaked a raw Git fatal diagnostic'
fi

mkdir "$work/not-git"
set +e
require_pinned_git_revision magnet "$work/not-git" "$missing_revision" origin main \
    > "$work/not-git.out" 2> "$work/not-git.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "non-Git source returned status $status"
grep -Fqx 'magnet source is not a Git checkout.' "$work/not-git.err" ||
    fail 'non-Git source did not identify the checkout problem'
if grep -Fq 'fatal:' "$work/not-git.err"; then
    fail 'non-Git source leaked a raw Git fatal diagnostic'
fi

set +e
require_pinned_git_revision magnet "$work/absent" "$missing_revision" origin main \
    > "$work/absent.out" 2> "$work/absent.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "absent checkout returned status $status"
grep -Fqx 'magnet checkout directory is unavailable.' "$work/absent.err" ||
    fail 'absent checkout did not identify the missing directory'
if grep -Fq 'fatal:' "$work/absent.err"; then
    fail 'absent checkout leaked a raw Git fatal diagnostic'
fi

printf '%s\n' 'operator Git diagnostics are actionable'
