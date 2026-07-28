#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Exercise the host-side credential transaction with real Git and ACLs while
# keeping image selection and parsing behind the existing fake Docker boundary.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly reviewed_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
command -v git >/dev/null || fail 'credential-install check requires git'
command -v getfacl >/dev/null || fail 'credential-install check requires getfacl'
command -v setfacl >/dev/null || fail 'credential-install check requires setfacl'
command -v setsid >/dev/null || fail 'credential-install check requires setsid'

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
checkout="$work/magnet-deploy"
api_checkout="$work/nmr-api-v1"
fixture_bin="$work/bin"
mkdir -p "$checkout/scripts" "$fixture_bin"
for name in \
    image-build-inputs.sh \
    inspect-provider-credential.py \
    operator-input.sh \
    provider-credential-install.sh \
    local-image-reference.sh \
    provider-secret-access.sh \
    resolve-image-identity.sh \
    toml-to-bash.py; do
    install -m 0755 -- "$reviewed_root/scripts/$name" "$checkout/scripts/$name"
done
install -m 0755 -- \
    "$reviewed_root/repository_checks/fixtures/fake-docker.sh" \
    "$fixture_bin/docker"

mkdir -p \
    "$checkout/containers/provider" \
    "$checkout/magnet_provider" \
    "$checkout/models/fixture/provider" \
    "$checkout/products/default/provider"
printf '%s\n' 'magnet_provider/' > "$checkout/containers/provider/image-inputs.txt"
printf '%s\n' '# fixture image input' > "$checkout/magnet_provider/placeholder.py"
printf '%s\n' \
    'capability_manifests = ["models/fixture/provider/deployment.toml"]' \
    > "$checkout/products/default/provider-deployment.toml"
printf '%s\n' 'PRODUCT=1' \
    > "$checkout/products/default/provider/product.py"
printf '%s\n' 'products/default/provider/product.py' \
    > "$checkout/products/default/provider/image-inputs.txt"
printf '%s\n' 'capability_key = "fixture"' \
    > "$checkout/models/fixture/provider/deployment.toml"
printf '%s\n' 'BINDING=1' \
    > "$checkout/models/fixture/provider/binding.py"
printf '%s\n' 'models/fixture/provider/binding.py' \
    > "$checkout/models/fixture/provider/image-inputs.txt"
printf '%s\n' '/config/deployments/' '/secrets/' > "$checkout/.gitignore"
git -C "$checkout" init -q
git -C "$checkout" config user.email test@example.invalid
git -C "$checkout" config user.name 'Repository test'
git -C "$checkout" add .
git -C "$checkout" commit -qm fixture
revision="$(git -C "$checkout" rev-parse HEAD)"

mkdir -p \
    "$checkout/config/deployments/local" \
    "$checkout/secrets/deployments/local" \
    "$api_checkout/secrets/run/starter-provider-api-credentials"
printf '%s\n' 'config' > "$checkout/config/deployments/local/provider.toml"
candidate="$api_checkout/secrets/run/starter-provider-api-credentials/provider-fw.signing.private.json"
printf '%s\n' 'first credential' > "$candidate"
destination_directory="$checkout/secrets/deployments/local"
destination="$destination_directory/provider.signing.private.json"
input_id="$(
    "$checkout/scripts/image-build-inputs.sh" id provider \
        "$revision" linux/amd64
)"

export PATH="$fixture_bin:$PATH"
export DEPLOYMENT_INPUT=local DEPLOYMENT_INPUT_ORIGIN='command line'
export PROFILE_INPUT=run PROFILE_INPUT_ORIGIN='command line'
export PROVIDER_REF_INPUT=provider:fw-a PROVIDER_REF_INPUT_ORIGIN='command line'
export NMR_API_V1_DIR_INPUT="$api_checkout" NMR_API_V1_DIR_INPUT_ORIGIN='command line'
export IMAGE_PLATFORM=linux/amd64
export FAKE_DOCKER_IMAGE_INPUT_ID="$input_id"
export FAKE_DOCKER_IMAGE_REVISION="$revision"
installer="$checkout/scripts/provider-credential-install.sh"

set +e
FAKE_DOCKER_IMAGE_INSPECT_STATUS=130 \
    "$installer" > "$work/cancelled.out" 2> "$work/cancelled.err"
status=$?
set -e
[[ "$status" == 130 && ! -s "$work/cancelled.out" && \
    ! -s "$work/cancelled.err" && ! -e "$destination" ]] ||
    fail 'credential image-inspection cancellation was not preserved before publication'

"$installer" > "$work/install.out" 2> "$work/install.err" ||
    fail "initial credential installation failed: $(<"$work/install.err")"
cmp -s -- "$candidate" "$destination" ||
    fail 'initial credential installation changed the source bytes'
# shellcheck source=scripts/provider-secret-access.sh
source "$checkout/scripts/provider-secret-access.sh"
provider_secret_has_acl "$destination" "$provider_secret_file_acl" ||
    fail 'initial credential installation did not apply the exact provider ACL'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'initial credential installation retained a staging file'

before_stat="$(stat -c '%i %y %z' -- "$destination")"
before_acl="$(provider_secret_observed_acl "$destination")"
"$installer" > "$work/noop.out" 2> "$work/noop.err" ||
    fail "identical credential installation failed: $(<"$work/noop.err")"
grep -Fq 'already installed' "$work/noop.out" ||
    fail 'identical credential installation did not report its no-op'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$before_stat" ]] ||
    fail 'identical credential installation mutated the installed inode'
[[ "$(provider_secret_observed_acl "$destination")" == "$before_acl" ]] ||
    fail 'identical credential installation mutated the installed ACL'

printf '%s\n' 'replacement credential' > "$candidate"
if setsid --wait "$installer" </dev/null > "$work/refused.out" 2> "$work/refused.err"; then
    fail 'credential replacement succeeded without confirmation or REPLACE=1'
else
    status=$?
fi
[[ "$status" == 2 ]] || fail "credential replacement refusal returned status $status"
grep -Fq 'already has a different signing credential' "$work/refused.err" ||
    fail 'credential replacement refusal did not identify the existing credential'
grep -Fq 'REPLACE=1' "$work/refused.err" ||
    fail 'credential replacement refusal did not identify the explicit automation input'
[[ "$(<"$destination")"$'\n' == 'first credential'$'\n' ]] ||
    fail 'credential replacement refusal changed the installed bytes'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$before_stat" ]] ||
    fail 'credential replacement refusal mutated the installed inode'
[[ "$(provider_secret_observed_acl "$destination")" == "$before_acl" ]] ||
    fail 'credential replacement refusal mutated the installed ACL'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'credential replacement refusal retained a staging file'

env REPLACE_INPUT=1 REPLACE_INPUT_ORIGIN='command line' \
    "$installer" > "$work/replaced.out" 2> "$work/replaced.err" ||
    fail "authorized credential replacement failed: $(<"$work/replaced.err")"
cmp -s -- "$candidate" "$destination" ||
    fail 'authorized credential replacement did not publish the selected bytes'
provider_secret_has_acl "$destination" "$provider_secret_file_acl" ||
    fail 'authorized credential replacement did not retain the exact provider ACL'
[[ "$(stat -c '%i' -- "$destination")" != "${before_stat%% *}" ]] ||
    fail 'authorized credential replacement did not publish a new staged inode'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'authorized credential replacement retained a staging file'
replaced_stat="$(stat -c '%i %y %z' -- "$destination")"

second_candidate="${candidate%/*}/provider-fw-rotation.signing.private.json"
printf '%s\n' 'second compatible credential' > "$second_candidate"
if setsid --wait "$installer" </dev/null > "$work/duplicate.out" 2> "$work/duplicate.err"; then
    fail 'duplicate credential identities were selected'
else
    status=$?
fi
[[ "$status" == 2 ]] || fail "duplicate credential identity returned status $status"
grep -Fq 'claim the same identity' "$work/duplicate.err" ||
    fail 'duplicate credential identity did not explain the source conflict'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
    fail 'duplicate credential identity mutated the installed inode'

printf '%s\n' 'provider credential installation transaction is coherent'
