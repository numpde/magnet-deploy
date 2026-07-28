#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly product="$repo_root/products/default/provider-deployment.toml"
readonly toml_adapter="$repo_root/scripts/toml-to-bash.py"

read_implementation_manifests() {
    python3 -B -P "$toml_adapter" strings "$product" implementation_manifests
}

check_implementation_runner() {
    local manifest=$1 runner checker
    [[ "$manifest" =~ ^models/[a-z0-9][a-z0-9_]*/provider/deployment\.toml$ ]] ||
        fail "provider product contains an unsupported implementation declaration: $manifest"
    # Product membership selects the capability; that capability's runner_ref
    # selects the independently owned runner check.
    runner="$(python3 -B -P "$toml_adapter" string \
        "$repo_root/$manifest" runner_ref)" || return
    [[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
        fail "provider capability declares an invalid runner_ref: $manifest"
    checker="$repo_root/models/$runner/runner/check-inputs.sh"
    [[ -f "$checker" && ! -L "$checker" && -x "$checker" ]] ||
        fail "provider capability runner has no executable input check: $runner"
    "$checker"
}

selection="$(read_implementation_manifests)" || exit $?
[[ -n "$selection" ]] || fail 'provider product declares no implementations'
mapfile -t manifests <<< "$selection"
for manifest in "${manifests[@]}"; do
    check_implementation_runner "$manifest"
done
