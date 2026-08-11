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

# A locally available pin is silent and requires no remote. `checkout` is
# deliberately readonly: sourced libraries must not collide with caller scope.
require_pinned_git_revision fixture "$checkout" "$present_revision" origin main \
    2> "$work/present.err" || fail 'available pinned revision was rejected'
[[ ! -s "$work/present.err" ]] ||
    fail 'available pinned revision emitted an operator diagnostic'

set +e
require_selected_git_revision nmr-api-v1-candidate "$checkout" "$missing_revision" \
    > "$work/missing-candidate.out" 2> "$work/missing-candidate.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "missing candidate returned status $status"
grep -Fqx 'Selected nmr-api-v1-candidate revision is not available in the selected checkout.' \
    "$work/missing-candidate.err" || fail 'missing candidate was described as a pin'
grep -Fqx 'Fetch or otherwise make that exact commit available in the checkout, then retry.' \
    "$work/missing-candidate.err" || fail 'missing candidate did not give exact-commit remediation'
if grep -Fq 'pinned' "$work/missing-candidate.err"; then
    fail 'missing candidate diagnostic retained pin terminology'
fi

# A configured remediation remote is optional. Missing configuration should
# explain how to inspect remotes rather than printing a doomed fetch command.
set +e
require_pinned_git_revision nmr-api-v1 "$checkout" "$missing_revision" origin main \
    > "$work/no-remote.out" 2> "$work/no-remote.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "missing remediation remote returned status $status"
grep -Fqx "The expected Git remote 'origin' is not configured in that checkout." \
    "$work/no-remote.err" || fail 'missing remote did not identify the configuration problem'
printf -v quoted_checkout '%q' "$checkout"
grep -Fqx "  git -C $quoted_checkout remote -v" "$work/no-remote.err" ||
    fail 'missing remote did not print the inspection command'
if grep -Fq 'fatal:' "$work/no-remote.err"; then
    fail 'missing remote leaked a raw Git fatal diagnostic'
fi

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
grep -Fqx "  git -C $quoted_checkout fetch origin main" "$work/missing.err" ||
    fail 'missing revision did not print the copy-pasteable fetch command'
if grep -Fq 'fatal:' "$work/missing.err"; then
    fail 'missing revision leaked a raw Git fatal diagnostic'
fi

# A shallow sibling often has the expected remote but not the pinned history.
printf '%s\n' second >> "$checkout/fixture.txt"
git -C "$checkout" add fixture.txt
git -C "$checkout" \
    -c user.name='Magnet check' \
    -c user.email='magnet-check@example.invalid' \
    commit -qm 'second fixture commit'
readonly shallow_checkout="$work/shallow sibling"
git clone -q --depth 1 "file://$checkout" "$shallow_checkout"
if git -C "$shallow_checkout" cat-file -e "$present_revision^{commit}" \
    >/dev/null 2>&1; then
    fail 'shallow fixture unexpectedly contains the older pinned revision'
fi
set +e
require_pinned_git_revision fixture "$shallow_checkout" "$present_revision" origin main \
    > "$work/shallow.out" 2> "$work/shallow.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "shallow missing revision returned status $status"
printf -v quoted_shallow_checkout '%q' "$shallow_checkout"
grep -Fqx 'This checkout is shallow. If the revision is still unavailable after that fetch:' \
    "$work/shallow.err" || fail 'shallow checkout did not explain its history limitation'
grep -Fqx "  git -C $quoted_shallow_checkout fetch --unshallow origin" \
    "$work/shallow.err" || fail 'shallow checkout did not print the unshallow command'
if grep -Fq 'fatal:' "$work/shallow.err"; then
    fail 'shallow checkout leaked a raw Git fatal diagnostic'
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

set +e
require_pinned_git_revision fixture "$checkout" not-a-commit origin main \
    > "$work/malformed.out" 2> "$work/malformed.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "malformed pin returned status $status"
grep -Fqx 'Pinned fixture revision is not one full lowercase Git commit ID.' \
    "$work/malformed.err" || fail 'malformed pin did not identify repository configuration error'
grep -Fqx 'This is a repository configuration error; update the reviewed pin before retrying.' \
    "$work/malformed.err" || fail 'malformed pin did not give repository-maintainer remediation'
if grep -Fq 'fatal:' "$work/malformed.err"; then
    fail 'malformed pin leaked a raw Git fatal diagnostic'
fi

set +e
require_selected_git_revision nmr-api-v1-candidate "$checkout" not-a-commit origin main \
    > "$work/malformed-candidate.out" 2> "$work/malformed-candidate.err"
status=$?
set -e
[[ "$status" == 2 ]] || fail "malformed candidate returned status $status"
grep -Fqx 'Selected nmr-api-v1-candidate revision is not one full lowercase Git commit ID.' \
    "$work/malformed-candidate.err" || fail 'malformed candidate was described as a pin'
grep -Fqx 'Select one exact candidate commit before retrying.' \
    "$work/malformed-candidate.err" || fail 'malformed candidate did not give operator remediation'

printf '%s\n' 'operator Git diagnostics are actionable'
