#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly inference_inputs="$runner_root/checkpoint-inference-inputs.sha256"
readonly build_lock="$runner_root/build-requirements.lock"
readonly expected_source_sha256=7dd01bd6cf7e1acdcaee0f0802983e6d1e4565873bf9441afdecc0cf0dc74809
readonly expected_inference_inputs_sha256=c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996
readonly expected_cpu_context_sha256=e61143fd59e9f7dda4a8982be29a6dbf02755409ce4b4a5f0bf8cb00d1146376
readonly expected_cuda13_context_sha256=e9168836beff58a64e071780573dcdd34f93bc1c0f0ec40a1a9258d2d5a8e7aa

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
    "$runner_root/checkpoint-inference-check.sh" \
    "$runner_root/checkpoint-inference-entrypoint.sh" \
    "$source_manifest" \
    "$inference_inputs"; do
    require_file "$path"
done

for target in cpu-x86_64 cuda13-x86_64; do
    target_root="$runner_root/targets/$target"
    for name in Dockerfile.runner Dockerfile.runner.dockerignore \
        checkpoint-inference-check.compose.yml checkpoint-inference-check.sh requirements.lock; do
        require_file "$target_root/$name"
    done
done
require_file "$runner_root/targets/cuda13-x86_64/checkpoint-inference-check.py"

cpu_context="$runner_root/targets/cpu-x86_64/Dockerfile.runner.dockerignore"
cuda13_context="$runner_root/targets/cuda13-x86_64/Dockerfile.runner.dockerignore"
for path in "$source_manifest" "$inference_inputs" "$cpu_context" "$cuda13_context"; do
    [[ "$(normalized_git_file_mode "$path")" == 100644 ]] ||
        fail "generated input must be non-executable: $path"
done
[[ "$(sha256sum "$source_manifest")" == "$expected_source_sha256  $source_manifest" ]] ||
    fail 'source manifest differs from its reviewed identity'
[[ "$(sha256sum "$inference_inputs")" == "$expected_inference_inputs_sha256  $inference_inputs" ]] ||
    fail 'checkpoint inference check manifest differs from its reviewed identity'
[[ "$(sha256sum "$cpu_context")" == "$expected_cpu_context_sha256  $cpu_context" ]] ||
    fail 'CPU Docker context differs from its reviewed identity'
[[ "$(sha256sum "$cuda13_context")" == "$expected_cuda13_context_sha256  $cuda13_context" ]] ||
    fail 'CUDA 13 Docker context differs from its reviewed identity'

cd "$model_root"
sha256sum --check --strict --quiet "$source_manifest"
sha256sum --check --strict --quiet "$inference_inputs"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed 's#^#magnet/#' magnet_closure.paths > "$tmp/expected-source-paths"
sed -E 's/^[0-9a-f]{64}  //' "$source_manifest" > "$tmp/source-paths"
cmp "$tmp/expected-source-paths" "$tmp/source-paths"

sed -E 's/^[0-9a-f]{64}  //' "$inference_inputs" > "$tmp/inference-input-paths"
[[ "$(wc -l < "$tmp/inference-input-paths")" == 6 ]] || fail 'checkpoint inference check must bind six artifacts'
sort -o "$tmp/inference-input-paths" "$tmp/inference-input-paths"
[[ -z "$(comm -23 "$tmp/inference-input-paths" "$tmp/source-paths")" ]] ||
    fail 'checkpoint inference check artifact is outside the source closure'

for context in "$cpu_context" "$cuda13_context"; do
    sed -n '/^!magnet\/.*[^\/]$/s/^!//p' "$context" > "$tmp/context-paths"
    cmp "$tmp/source-paths" "$tmp/context-paths"
    [[ "$(sed -n '1p' "$context")" == '*' ]] || fail "Docker context must deny by default: $context"
    [[ -z "$(sed -n '2,$p' "$context" | grep -F '*' || true)" ]] ||
        fail "Docker context may admit exact paths only: $context"
done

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

docker compose \
    -f "$runner_root/targets/cpu-x86_64/checkpoint-inference-check.compose.yml" \
    config --quiet
GPU_DEVICE=GPU-00000000-0000-0000-0000-000000000000 \
    docker compose \
        -f "$runner_root/targets/cuda13-x86_64/checkpoint-inference-check.compose.yml" \
        config --quiet
