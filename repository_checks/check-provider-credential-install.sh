#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Exercise the host-side credential transaction with real Git while keeping
# image selection and parsing behind the existing fake Docker boundary.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly reviewed_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
command -v git >/dev/null || fail 'credential-install check requires git'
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
    provider-implementation-manifest.py \
    provider-product-admission.sh \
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
    "$checkout/products/default/provider" \
    "$checkout/products/g01_local/provider"
printf '%s\n' 'magnet_provider/' > "$checkout/containers/provider/image-inputs.txt"
printf '%s\n' '# fixture image input' > "$checkout/magnet_provider/placeholder.py"
printf '%s\n' \
    'product_id = "default"' \
    'implementation_manifests = ["models/fixture/provider/deployment.toml"]' \
    > "$checkout/products/default/provider-deployment.toml"
printf '%s\n' 'PRODUCT=1' \
    > "$checkout/products/default/provider/product.py"
printf '%s\n' 'products/default/provider/product.py' \
    > "$checkout/products/default/provider/image-inputs.txt"
printf '%s\n' \
    'product_id = "g01_local"' \
    'implementation_manifests = ["models/fixture/provider/deployment.toml"]' \
    > "$checkout/products/g01_local/provider-deployment.toml"
printf '%s\n' 'PRODUCT=2' \
    > "$checkout/products/g01_local/provider/product.py"
printf '%s\n' 'products/g01_local/provider/product.py' \
    > "$checkout/products/g01_local/provider/image-inputs.txt"
printf '%s\n' 'implementation_ref = "fixture"' \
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
    "$api_checkout/secrets/run/providers/fw-a"
printf '%s\n' 'config' > "$checkout/config/deployments/local/provider.toml"
printf '%s\n' \
    'schema_id = "magnet.provider.deployment.targets.v1"' \
    'product_id = "default"' \
    > "$checkout/config/deployments/local/deployment.toml"
candidate="$api_checkout/secrets/run/providers/fw-a/signing.private.json"
printf '%s\n' 'first credential' > "$candidate"
destination_directory="$checkout/secrets/deployments/local"
destination="$destination_directory/provider.signing.private.json"
input_id="$(
    "$checkout/scripts/image-build-inputs.sh" id provider \
        "$revision" linux/amd64
)"

export PATH="$fixture_bin:$PATH"
export DEPLOYMENT_INPUT=local DEPLOYMENT_INPUT_ORIGIN='command line'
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
[[ "$(stat -c '%u %a' -- "$destination")" == "$(id -u) 600" ]] ||
    fail 'initial credential installation is not operator-owned mode 0600'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'initial credential installation retained a staging file'

before_stat="$(stat -c '%i %y %z' -- "$destination")"
"$installer" > "$work/noop.out" 2> "$work/noop.err" ||
    fail "identical credential installation failed: $(<"$work/noop.err")"
grep -Fq 'already installed' "$work/noop.out" ||
    fail 'identical credential installation did not report its no-op'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$before_stat" ]] ||
    fail 'identical credential installation mutated the installed inode'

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
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'credential replacement refusal retained a staging file'

env REPLACE_INPUT=1 REPLACE_INPUT_ORIGIN='command line' \
    "$installer" > "$work/replaced.out" 2> "$work/replaced.err" ||
    fail "authorized credential replacement failed: $(<"$work/replaced.err")"
cmp -s -- "$candidate" "$destination" ||
    fail 'authorized credential replacement did not publish the selected bytes'
[[ "$(stat -c '%u %a' -- "$destination")" == "$(id -u) 600" ]] ||
    fail 'authorized credential replacement is not operator-owned mode 0600'
[[ "$(stat -c '%i' -- "$destination")" != "${before_stat%% *}" ]] ||
    fail 'authorized credential replacement did not publish a new staged inode'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.signing.private.json.tmp.*' -print -quit)" ]] ||
    fail 'authorized credential replacement retained a staging file'
replaced_stat="$(stat -c '%i %y %z' -- "$destination")"

# G01 must select its committed input identity, not merely pass a fake parser.
targets="$checkout/config/deployments/local/deployment.toml"
printf '%s\n' \
    'schema_id = "magnet.provider.deployment.targets.v1"' \
    'product_id = "g01_local"' > "$targets"
g01_input_id="$("$checkout/scripts/image-build-inputs.sh" id provider "$revision" linux/amd64 g01_local)"
[[ "$g01_input_id" != "$input_id" ]] || fail 'fixture products have identical input identities'
FAKE_DOCKER_IMAGE_INPUT_ID="$g01_input_id" \
    "$installer" > "$work/g01.out" 2> "$work/g01.err" ||
    fail "G01 credential image selection failed: $(<"$work/g01.err")"
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
    fail 'G01 identical-credential validation changed the destination'
printf '%s\n' 'third credential' > "$candidate"
if env FAKE_DOCKER_IMAGE_INPUT_ID="$g01_input_id" \
    FAKE_CONFIG_TARGETS_MUTATION_FILE="$targets" \
    REPLACE_INPUT=1 REPLACE_INPUT_ORIGIN='command line' \
    "$installer" > "$work/drift.out" 2> "$work/drift.err"; then
    fail 'changed deployment targets authorized credential publication'
fi
grep -Fq 'target selection changed' "$work/drift.err" ||
    fail 'target drift rejection did not explain the changed selection'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
    fail 'target drift changed the installed credential'
[[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.*.tmp.*' -print -quit)" ]] ||
    fail 'credential validation retained a private staging file'
for selection in \
    'schema_id = "wrong"' \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "missing"'; do
    printf '%s\n' "$selection" > "$targets"
    docker_marker="$work/rejected-target-docker"
    if FAKE_DOCKER_MARKER="$docker_marker" "$installer" > "$work/target.out" 2> "$work/target.err"; then
        fail 'damaged target selection was admitted for credentials'
    fi
    [[ ! -e "$docker_marker" && "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
        fail 'damaged target selection reached Docker or changed credentials'
done
printf '%s\n' \
    'schema_id = "magnet.provider.deployment.targets.v1"' \
    'product_id = "default"' > "$targets"
real_sha256sum="$(command -v sha256sum)"
printf '%s\n' \
    '#!/bin/sh' \
    'case "${FAKE_HASH_FAILURE_POINT:-}:$(readlink /proc/self/fd/0)" in' \
    '  initial:*/.provider.targets.tmp.*|final:*/config/deployments/local/deployment.toml) exit 7 ;;' \
    'esac' \
    'exec "$FAKE_REAL_SHA256SUM" "$@"' > "$fixture_bin/sha256sum"
chmod 0755 "$fixture_bin/sha256sum"
export FAKE_REAL_SHA256SUM="$real_sha256sum"
for failure_point in initial final; do
    if env FAKE_HASH_FAILURE_POINT="$failure_point" \
        REPLACE_INPUT=1 REPLACE_INPUT_ORIGIN='command line' \
        "$installer" > "$work/hash.out" 2> "$work/hash.err"; then
        fail "failed $failure_point target hash authorized credential publication"
    fi
    grep -Fq 'SHA-256 calculation failed' "$work/hash.err" ||
        fail "$failure_point target hash failure did not identify the blocked proof"
    [[ "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
        fail "$failure_point target hash failure changed the installed credential"
    [[ -z "$(find "$destination_directory" -maxdepth 1 -name '.provider.*.tmp.*' -print -quit)" ]] ||
        fail "$failure_point target hash failure retained private staging files"
done
printf '%s\n' 'replacement credential' > "$candidate"

if FAKE_CREDENTIAL_PROVIDER_REF=provider:other \
    setsid --wait "$installer" </dev/null \
    > "$work/misbound.out" 2> "$work/misbound.err"; then
    fail 'credential with an identity different from provider.toml was installed'
else
    status=$?
fi
[[ "$status" == 2 ]] || fail "misbound credential returned status $status"
grep -Fq 'does not match deployment provider.toml' "$work/misbound.err" ||
    fail 'misbound credential did not identify the configuration mismatch'
[[ "$(stat -c '%i %y %z' -- "$destination")" == "$replaced_stat" ]] ||
    fail 'misbound credential mutated the installed inode'

printf '%s\n' 'provider credential installation transaction is coherent'
