#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly artifacts="$runner_root/checkpoint-artifacts.sha256"
readonly build_lock="$runner_root/build-requirements.lock"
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

for target in cpu-x86_64 cuda13-x86_64; do
    target_root="$runner_root/targets/$target"
    for name in Dockerfile.runner Dockerfile.runner.dockerignore \
        requirements.lock serve.compose.yml; do
        require_file "$target_root/$name"
    done
done
cpu_context="$runner_root/targets/cpu-x86_64/Dockerfile.runner.dockerignore"
cuda13_context="$runner_root/targets/cuda13-x86_64/Dockerfile.runner.dockerignore"
for path in "$source_manifest" "$artifacts" \
    "$cpu_context" "$cuda13_context"; do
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
    for target in cpu-x86_64 cuda13-x86_64; do
        grep -Fxq -- "$line" "$runner_root/targets/$target/requirements.lock" ||
            fail "build backend lock differs from $target runtime lock"
    done
done < "$build_lock"

for target in cpu-x86_64 cuda13-x86_64; do
    dockerfile="$runner_root/targets/$target/Dockerfile.runner"
    grep -q '^FROM ' "$dockerfile" || fail "runner image has no base: $dockerfile"
    [[ -z "$(grep '^FROM ' "$dockerfile" | grep -v '@sha256:' || true)" ]] ||
        fail "runner image bases must be digest-pinned: $dockerfile"
done

RUNNER_IMAGE_REF=magnet-deploy/check-inputs:local \
    docker compose \
        -f "$runner_root/serve.compose.yml" \
        -f "$runner_root/targets/cpu-x86_64/serve.compose.yml" \
        -f "$runner_root/serve-check.compose.yml" \
        config --quiet
RUNNER_IMAGE_REF=magnet-deploy/check-inputs:local \
GPU_DEVICE=GPU-00000000-0000-0000-0000-000000000000 \
    docker compose \
        -f "$runner_root/serve.compose.yml" \
        -f "$runner_root/targets/cuda13-x86_64/serve.compose.yml" \
        -f "$runner_root/serve-check.compose.yml" \
        config --quiet
