#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly model_root="$(realpath -e -- "$runner_root/..")"
readonly target_root="$runner_root/targets/cpu-x86_64"
readonly source_manifest="$runner_root/magnet-closure.sha256"
readonly smoke_manifest="$runner_root/checkpoint-smoke.sha256"
readonly context_policy="$target_root/Dockerfile.runner.dockerignore"
readonly expected_source_manifest_sha256=7dd01bd6cf7e1acdcaee0f0802983e6d1e4565873bf9441afdecc0cf0dc74809
readonly expected_smoke_manifest_sha256=c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996
readonly expected_context_policy_sha256=ff2bc258cf6d30400056230d310690c48a209a3d7fa5ed7fd0ad8684b900c9f0

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

require_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail "expected a regular non-symlink file: $1"
}

require_text() {
    local path=$1 expected=$2
    grep -Fq -- "$expected" "$path" || fail "missing reviewed posture in $path: $expected"
}

for path in \
    "$model_root/magnet_closure.paths" \
    "$model_root/render_magnet_closure.sh" \
    "$runner_root/checkpoint-smoke-entrypoint.sh" \
    "$source_manifest" \
    "$smoke_manifest" \
    "$target_root/build-requirements.lock" \
    "$target_root/checkpoint-smoke.compose.yml" \
    "$target_root/checkpoint-smoke.sh" \
    "$target_root/Dockerfile.runner" \
    "$context_policy" \
    "$target_root/requirements.lock"; do
    require_file "$path"
done
for path in "$source_manifest" "$smoke_manifest" "$context_policy"; do
    [[ "$(stat -c %a "$path")" == 644 ]] || fail "generated input must have mode 0644: $path"
done

[[ "$(sha256sum "$source_manifest")" == "$expected_source_manifest_sha256  $source_manifest" ]] ||
    fail 'source manifest differs from its reviewed identity'
[[ "$(sha256sum "$smoke_manifest")" == "$expected_smoke_manifest_sha256  $smoke_manifest" ]] ||
    fail 'checkpoint smoke manifest differs from its reviewed identity'
[[ "$(sha256sum "$context_policy")" == "$expected_context_policy_sha256  $context_policy" ]] ||
    fail 'runner Docker context policy differs from its reviewed identity'

cd "$model_root"
sha256sum --check --strict --quiet "$source_manifest"
sha256sum --check --strict --quiet "$smoke_manifest"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed 's#^#magnet/#' magnet_closure.paths > "$tmp/expected-source-paths"
sed -E 's/^[0-9a-f]{64}  //' "$source_manifest" > "$tmp/source-paths"
cmp "$tmp/expected-source-paths" "$tmp/source-paths"

sed -E 's/^[0-9a-f]{64}  //' "$smoke_manifest" > "$tmp/smoke-paths"
[[ "$(wc -l < "$tmp/smoke-paths")" == 6 ]] || fail 'checkpoint smoke must bind exactly six artifacts'
sort -o "$tmp/smoke-paths" "$tmp/smoke-paths"
[[ -z "$(comm -23 "$tmp/smoke-paths" "$tmp/source-paths")" ]] ||
    fail 'checkpoint smoke artifact is outside the source closure'

sed -n '/^!magnet\/.*[^\/]$/s/^!//p' "$context_policy" > "$tmp/context-paths"
cmp "$tmp/source-paths" "$tmp/context-paths"
[[ "$(sed -n '1p' "$context_policy")" == '*' ]] || fail 'runner Docker context must deny by default'
[[ -z "$(sed -n '2,$p' "$context_policy" | grep -F '*' || true)" ]] ||
    fail 'runner Docker context may admit exact paths only'

while IFS= read -r line; do
    grep -Fxq -- "$line" "$target_root/requirements.lock" ||
        fail 'Antlr build backend lock differs from the runtime lock'
done < "$target_root/build-requirements.lock"

dockerfile="$target_root/Dockerfile.runner"
grep -q '^FROM ' "$dockerfile" || fail 'runner image has no base image'
[[ -z "$(grep '^FROM ' "$dockerfile" | grep -v '@sha256:' || true)" ]] ||
    fail 'runner image bases must be digest-pinned'
for expected in '--require-hashes' '--no-deps' '--only-binary=:all:' \
    '--no-binary=antlr4-python3-runtime' '--no-build-isolation-package=antlr4-python3-runtime' \
    'uv pip check --system' '! -type d ! -type f' 'USER 65534:65534'; do
    require_text "$dockerfile" "$expected"
done

compose="$target_root/checkpoint-smoke.compose.yml"
for expected in 'platform: linux/amd64' 'user: "65534:65534"' 'network_mode: none' \
    'read_only: true' 'cap_drop:' 'no-new-privileges:true' 'pids_limit:' \
    'mem_limit: 4g' 'memswap_limit: 4g' 'cpus: 4.0' 'noexec,nosuid,nodev'; do
    require_text "$compose" "$expected"
done
for forbidden in 'volumes:' 'privileged:' '/var/run/docker.sock' 'device_requests:'; do
    [[ -z "$(grep -F -- "$forbidden" "$compose" || true)" ]] || fail "forbidden Compose posture: $forbidden"
done
docker compose -f "$compose" config --quiet

for expected in 'repo_digest' 'flock -x' 'trap cleanup EXIT' 'down --remove-orphans' \
    'build checkpoint-smoke' 'run --rm --no-deps --no-TTY checkpoint-smoke'; do
    require_text "$target_root/checkpoint-smoke.sh" "$expected"
done
for expected in 'source_manifest' 'artifact_manifest' '! -type d ! -type f' 'exec "$@"'; do
    require_text "$runner_root/checkpoint-smoke-entrypoint.sh" "$expected"
done
