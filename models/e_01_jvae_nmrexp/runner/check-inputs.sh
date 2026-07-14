#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly smoke_manifest="$runner_root/checkpoint-smoke.sha256"
readonly build_lock="$runner_root/build-requirements.lock"
readonly expected_source_sha256=7dd01bd6cf7e1acdcaee0f0802983e6d1e4565873bf9441afdecc0cf0dc74809
readonly expected_smoke_sha256=c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996
readonly expected_cpu_context_sha256=4b3351ba2cb28c75aae2812e95358c551cd7786148418fddd5482cb0b13d2cac
readonly expected_cuda13_context_sha256=07f8d2f5fa25388d3e40fcff431543982415706dd742ec97a5018563a2234fee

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
    "$runner_root/checkpoint-smoke-entrypoint.sh" \
    "$source_manifest" \
    "$smoke_manifest"; do
    require_file "$path"
done

for target in cpu-x86_64 cuda13-x86_64; do
    target_root="$runner_root/targets/$target"
    for name in Dockerfile.runner Dockerfile.runner.dockerignore \
        checkpoint-smoke.compose.yml checkpoint-smoke.sh requirements.lock; do
        require_file "$target_root/$name"
    done
done
require_file "$runner_root/targets/cuda13-x86_64/checkpoint-smoke.py"

cpu_context="$runner_root/targets/cpu-x86_64/Dockerfile.runner.dockerignore"
cuda13_context="$runner_root/targets/cuda13-x86_64/Dockerfile.runner.dockerignore"
for path in "$source_manifest" "$smoke_manifest" "$cpu_context" "$cuda13_context"; do
    [[ "$(normalized_git_file_mode "$path")" == 100644 ]] ||
        fail "generated input must be non-executable: $path"
done
[[ "$(sha256sum "$source_manifest")" == "$expected_source_sha256  $source_manifest" ]] ||
    fail 'source manifest differs from its reviewed identity'
[[ "$(sha256sum "$smoke_manifest")" == "$expected_smoke_sha256  $smoke_manifest" ]] ||
    fail 'checkpoint smoke manifest differs from its reviewed identity'
[[ "$(sha256sum "$cpu_context")" == "$expected_cpu_context_sha256  $cpu_context" ]] ||
    fail 'CPU Docker context differs from its reviewed identity'
[[ "$(sha256sum "$cuda13_context")" == "$expected_cuda13_context_sha256  $cuda13_context" ]] ||
    fail 'CUDA 13 Docker context differs from its reviewed identity'

cd "$model_root"
sha256sum --check --strict --quiet "$source_manifest"
sha256sum --check --strict --quiet "$smoke_manifest"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed 's#^#magnet/#' magnet_closure.paths > "$tmp/expected-source-paths"
sed -E 's/^[0-9a-f]{64}  //' "$source_manifest" > "$tmp/source-paths"
cmp "$tmp/expected-source-paths" "$tmp/source-paths"

sed -E 's/^[0-9a-f]{64}  //' "$smoke_manifest" > "$tmp/smoke-paths"
[[ "$(wc -l < "$tmp/smoke-paths")" == 6 ]] || fail 'checkpoint smoke must bind six artifacts'
sort -o "$tmp/smoke-paths" "$tmp/smoke-paths"
[[ -z "$(comm -23 "$tmp/smoke-paths" "$tmp/source-paths")" ]] ||
    fail 'checkpoint smoke artifact is outside the source closure'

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
    -f "$runner_root/targets/cpu-x86_64/checkpoint-smoke.compose.yml" \
    config --quiet
GPU_DEVICE=GPU-00000000-0000-0000-0000-000000000000 \
    docker compose \
        -f "$runner_root/targets/cuda13-x86_64/checkpoint-smoke.compose.yml" \
        config --quiet
