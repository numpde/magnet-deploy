#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly product="$repo_root/products/default/provider-deployment.toml"
readonly toml_adapter="$repo_root/scripts/toml-to-bash.py"
readonly manifest_reader="$repo_root/scripts/provider-implementation-manifest.py"

read_implementation_manifests() {
    python3 -B -P "$toml_adapter" strings "$product" implementation_manifests
}

check_implementation_runner() {
    local manifest=$1 facts runner checker
    [[ "$manifest" =~ ^models/[a-z0-9][a-z0-9_]*/provider/deployment\.toml$ ]] ||
        fail "provider product contains an unsupported implementation declaration: $manifest"
    # Product membership selects the implementation; its runner_ref selects the
    # independently owned runner check. An implementation without a runner has
    # no runner inputs to inspect.
    facts="$(python3 -B -P "$manifest_reader" "$repo_root/$manifest")" || return
    runner="$(sed -n 's/^runner_ref=//p' <<< "$facts")"
    [[ -n "$runner" ]] || return 0
    checker="$repo_root/models/$runner/runner/check-inputs.sh"
    [[ -f "$checker" && ! -L "$checker" && -x "$checker" ]] ||
        fail "provider implementation runner has no executable input check: $runner"
    "$checker"
}

selection="$(read_implementation_manifests)" || exit $?
[[ -n "$selection" ]] || fail 'provider product declares no implementations'
mapfile -t manifests <<< "$selection"
for manifest in "${manifests[@]}"; do
    check_implementation_runner "$manifest"
done
