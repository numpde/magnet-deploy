#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
shopt -s dotglob nullglob

# Verify common E01 runner declarations and target restart posture without
# mutation. No arguments prove every target; --target narrows only the
# target-specific checks used by one selected build or runtime check.

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly artifacts="$runner_root/checkpoint-artifacts.sha256"
readonly build_lock="$runner_root/build-requirements.lock"
readonly targets_root="$runner_root/targets"
readonly identity_locator="$runner_root/identity-source.txt"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

require_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail "expected a regular non-symlink file: $1"
}

selected_target=''
case "$#" in
    0) ;;
    2)
        [[ "$1" == --target ]] ||
            fail "usage: $0 [--target TARGET]"
        selected_target=$2
        [[ "$selected_target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
            fail 'TARGET must match ^[a-z0-9][a-z0-9_-]*$'
        ;;
    *) fail "usage: $0 [--target TARGET]" ;;
esac
readonly selected_target

require_rendered_restart_policy() {
    local expected=$1 actual
    shift
    actual=$(
        docker compose "$@" config runner-e01 --format json |
        sed -nE 's/^[[:space:]]*"restart":[[:space:]]*"([^"]+)",?$/\1/p'
    ) || fail 'could not render the runner Compose policy'
    [[ -n "$actual" && "$actual" != *$'\n'* ]] ||
        fail 'expected exactly one rendered runner restart policy'
    [[ "$actual" == "$expected" ]] ||
        fail "expected rendered runner restart policy $expected; found $actual"
}

# Git transports regular-file executable intent, not the checkout's umask bits.
normalized_git_file_mode() {
    local mode
    mode=$(stat -c %a -- "$1")
    if (( (8#$mode & 0100) != 0 )); then
        printf '100755\n'
    else
        printf '100644\n'
    fi
}

for path in \
    "$model_root/magnet_closure.paths" \
    "$model_root/render_magnet_closure.sh" \
    "$build_lock" \
    "$runner_root/Dockerfile.runner" \
    "$identity_locator" \
    "$runner_root/image-inputs.txt" \
    "$runner_root/runner-entrypoint.sh" \
    "$runner_root/serve-check-input.json" \
    "$runner_root/serve-check.compose.yml" \
    "$runner_root/serve.compose.yml" \
    "$runner_root/serve.sh" \
    "$runner_root/serve_check.py" \
    "$source_manifest" \
    "$artifacts"; do
    require_file "$path"
done

mapfile -t identity_sources < "$identity_locator"
[[ ${#identity_sources[@]} -eq 1 && -n "${identity_sources[0]}" ]] ||
    fail "runner identity source must be one nonempty line: $identity_locator"
identity_source=${identity_sources[0]}
require_file "$model_root/../../$identity_source"
grep -Fxq "models/${model_root##*/}/runner/identity-source.txt" \
    "$runner_root/image-inputs.txt" ||
    fail 'runner image inputs omit the identity locator'
grep -Fxq "$identity_source" "$runner_root/image-inputs.txt" ||
    fail 'runner image inputs omit the selected identity source'

[[ -d "$targets_root" && ! -L "$targets_root" ]] ||
    fail "expected a non-symlink targets directory: $targets_root"
if [[ -n "$selected_target" ]]; then
    target_roots=("$targets_root/$selected_target")
else
    target_roots=("$targets_root"/*)
fi
((${#target_roots[@]} > 0)) || fail "runner has no targets: $targets_root"
readonly -a target_roots

for target_root in "${target_roots[@]}"; do
    [[ -d "$target_root" && ! -L "$target_root" ]] ||
        fail "expected a non-symlink target directory: $target_root"
    target=${target_root##*/}
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail "invalid runner target name: $target"
    for name in Dockerfile.lock requirements.lock serve.compose.yml; do
        require_file "$target_root/$name"
    done
done
for path in "$source_manifest" "$artifacts" \
    "$runner_root/image-inputs.txt"; do
    [[ "$(normalized_git_file_mode "$path")" == 100644 ]] ||
        fail "runner input must be non-executable: $path"
done
# The closure checker binds the copied source and reviewed artifact manifests.
# Check those identities before consuming either file list below.
"$model_root/render_magnet_closure.sh" --check-installed

cd "$model_root"
sha256sum --check --strict --quiet "$source_manifest"
sha256sum --check --strict --quiet "$artifacts"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed 's#^#magnet/#' magnet_closure.paths > "$tmp/expected-source-paths"
sed -E 's/^[0-9a-f]{64}  //' "$source_manifest" > "$tmp/source-paths"
cmp "$tmp/expected-source-paths" "$tmp/source-paths"

sed -E 's/^[0-9a-f]{64}  //' "$artifacts" > "$tmp/artifact-paths"
sort -o "$tmp/artifact-paths" "$tmp/artifact-paths"
[[ -z "$(comm -23 "$tmp/artifact-paths" "$tmp/source-paths")" ]] ||
    fail 'checkpoint artifact is outside the source closure'

while IFS= read -r line; do
    for target_root in "${target_roots[@]}"; do
        grep -Fxq -- "$line" "$target_root/requirements.lock" ||
            fail "build backend lock differs from ${target_root##*/} runtime lock"
    done
done < "$build_lock"

dockerfile="$runner_root/Dockerfile.runner"
grep -q '^FROM ' "$dockerfile" || fail "runner image has no base: $dockerfile"
[[ -z "$(grep '^FROM ' "$dockerfile" | grep -v '@sha256:' || true)" ]] ||
    fail "runner image bases must be digest-pinned: $dockerfile"
[[ "$(grep -Fxc 'ARG RUNNER_TARGET' "$dockerfile")" == 1 ]] ||
    fail "runner image must declare one RUNNER_TARGET selector: $dockerfile"
[[ "$(grep -Fxc 'ARG RUNNER_REF' "$dockerfile")" == 1 && \
    "$(grep -Fxc 'ARG RUNNER_CONTRACT_ID' "$dockerfile")" == 1 ]] ||
    fail "runner image must declare its runner and contract identities: $dockerfile"
[[ "$(grep -Fxc 'LABEL io.magnet.runner.ref="$RUNNER_REF"' "$dockerfile")" == 1 && \
    "$(grep -Fxc 'LABEL io.magnet.runner.contract-id="$RUNNER_CONTRACT_ID"' "$dockerfile")" == 1 ]] ||
    fail "runner image must publish its runner and contract identities: $dockerfile"
[[ "$(grep -Fxc 'LABEL io.magnet.runner.target="$RUNNER_TARGET"' "$dockerfile")" == 1 ]] ||
    fail "runner image must record its selected RUNNER_TARGET: $dockerfile"
expected_lock_copy="COPY models/${model_root##*/}/runner/targets/\${RUNNER_TARGET}/requirements.lock /tmp/requirements.lock"
actual_lock_copies=$(grep -E '^COPY models/.*/runner/targets/.*/requirements\.lock /tmp/requirements\.lock$' "$dockerfile" || true)
[[ "$actual_lock_copies" == "$expected_lock_copy" ]] ||
    fail "runner image must select exactly one target requirements lock with RUNNER_TARGET: $dockerfile"
[[ "$(grep -Ec -- '--(extra-)?index-url' "$dockerfile")" == 0 ]] ||
    fail "runner image must consume package indexes from the generated target lock: $dockerfile"

export E01_RUNNER_IMAGE_REF=magnet-deploy/check-inputs:local
export RUNNER_CHECK_IMAGE_REF=magnet-deploy/check-inputs:local
# Config rendering cannot grant device access. This syntactically valid dummy
# satisfies the current CUDA overlay while the runtime still requires an
# operator-selected GPU UUID.
export E01_GPU_DEVICE=GPU-00000000-0000-0000-0000-000000000000
for target_root in "${target_roots[@]}"; do
    compose_files=(
        -f "$runner_root/serve.compose.yml"
        -f "$target_root/serve.compose.yml"
    )
    require_rendered_restart_policy unless-stopped "${compose_files[@]}"
    require_rendered_restart_policy no "${compose_files[@]}" \
        -f "$runner_root/serve-check.compose.yml"
done
