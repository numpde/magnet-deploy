#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
shopt -s dotglob nullglob

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly artifacts="$runner_root/checkpoint-artifacts.sha256"
readonly build_lock="$runner_root/build-requirements.lock"
readonly targets_root="$runner_root/targets"
readonly expected_artifacts_sha256=c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

require_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail "expected a regular non-symlink file: $1"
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

[[ -d "$targets_root" && ! -L "$targets_root" ]] ||
    fail "expected a non-symlink targets directory: $targets_root"
target_roots=("$targets_root"/*)
((${#target_roots[@]} > 0)) || fail "runner has no targets: $targets_root"
readonly -a target_roots

for target_root in "${target_roots[@]}"; do
    [[ -d "$target_root" && ! -L "$target_root" ]] ||
        fail "expected a non-symlink target directory: $target_root"
    target=${target_root##*/}
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail "invalid runner target name: $target"
    for name in Dockerfile.runner Dockerfile.runner.dockerignore \
        requirements.lock serve.compose.yml; do
        require_file "$target_root/$name"
    done
done
for path in "$source_manifest" "$artifacts"; do
    [[ "$(normalized_git_file_mode "$path")" == 100644 ]] ||
        fail "generated input must be non-executable: $path"
done
for target_root in "${target_roots[@]}"; do
    path="$target_root/Dockerfile.runner.dockerignore"
    [[ "$(normalized_git_file_mode "$path")" == 100644 ]] ||
        fail "generated input must be non-executable: $path"
done
[[ "$(sha256sum "$artifacts")" == "$expected_artifacts_sha256  $artifacts" ]] ||
    fail 'checkpoint artifact manifest differs from its reviewed identity'

cd "$model_root"
sha256sum --check --strict --quiet "$source_manifest"
sha256sum --check --strict --quiet "$artifacts"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed 's#^#magnet/#' magnet_closure.paths > "$tmp/expected-source-paths"
sed -E 's/^[0-9a-f]{64}  //' "$source_manifest" > "$tmp/source-paths"
cmp "$tmp/expected-source-paths" "$tmp/source-paths"

sed -E 's/^[0-9a-f]{64}  //' "$artifacts" > "$tmp/artifact-paths"
[[ "$(wc -l < "$tmp/artifact-paths")" == 6 ]] ||
    fail 'checkpoint manifest must bind six artifacts'
sort -o "$tmp/artifact-paths" "$tmp/artifact-paths"
[[ -z "$(comm -23 "$tmp/artifact-paths" "$tmp/source-paths")" ]] ||
    fail 'checkpoint artifact is outside the source closure'

# This local-only mode shares the writer's exact path projection. Default
# checks therefore catch any admitted provider/runner leaf, not only Magnet.
"$model_root/render_magnet_closure.sh" --check-installed

while IFS= read -r line; do
    for target_root in "${target_roots[@]}"; do
        grep -Fxq -- "$line" "$target_root/requirements.lock" ||
            fail "build backend lock differs from ${target_root##*/} runtime lock"
    done
done < "$build_lock"

for target_root in "${target_roots[@]}"; do
    dockerfile="$target_root/Dockerfile.runner"
    grep -q '^FROM ' "$dockerfile" || fail "runner image has no base: $dockerfile"
    [[ -z "$(grep '^FROM ' "$dockerfile" | grep -v '@sha256:' || true)" ]] ||
        fail "runner image bases must be digest-pinned: $dockerfile"
done

export RUNNER_IMAGE_REF=magnet-deploy/check-inputs:local
# Config rendering cannot grant device access. This syntactically valid dummy
# satisfies the current CUDA overlay while the runtime still requires an
# operator-selected GPU UUID.
export GPU_DEVICE=GPU-00000000-0000-0000-0000-000000000000
for target_root in "${target_roots[@]}"; do
    docker compose \
        -f "$runner_root/serve.compose.yml" \
        -f "$target_root/serve.compose.yml" \
        -f "$runner_root/serve-check.compose.yml" \
        config --quiet
done
