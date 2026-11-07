#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly products_root="$repo_root/products"
readonly toml_adapter="$repo_root/scripts/toml-to-bash.py"
readonly manifest_reader="$repo_root/scripts/provider-implementation-manifest.py"
declare -A checked_runners=()

read_implementation_manifests() {
    python3 -B -P "$toml_adapter" strings "$1" implementation_manifests
}

check_implementation_runner() {
    local manifest=$1 facts runner checker
    [[ "$manifest" =~ ^models/[a-z0-9][a-z0-9_]*/provider/deployment\.toml$ ]] ||
        fail "provider product contains an unsupported implementation declaration: $manifest"
    # Product membership selects the implementation; its runner_ref selects the
    # independently owned runner check. One runner may serve several products.
    facts="$(python3 -B -P "$manifest_reader" "$repo_root/$manifest")" || return
    runner="$(sed -n 's/^runner_ref=//p' <<< "$facts")"
    [[ -n "$runner" ]] || return 0
    [[ ! -v "checked_runners[$runner]" ]] || return 0
    checker="$repo_root/models/$runner/runner/check-inputs.sh"
    [[ -f "$checker" && ! -L "$checker" && -x "$checker" ]] ||
        fail "provider implementation runner has no executable input check: $runner"
    "$checker"
    checked_runners["$runner"]=1
}

[[ -d "$products_root" && ! -L "$products_root" ]] ||
    fail "the repository has no regular products directory"
product_dirs=("$products_root"/*/)
(("${#product_dirs[@]}" > 0)) || fail "the repository declares no provider products"
for product_dir in "${product_dirs[@]}"; do
    product_dir=${product_dir%/}
    [[ -d "$product_dir" && ! -L "$product_dir" ]] ||
        fail "provider product directory is invalid: $product_dir"
    product="$product_dir/provider-deployment.toml"
    [[ -f "$product" && ! -L "$product" ]] ||
        fail "provider product has no regular deployment manifest: $product"
    selection="$(read_implementation_manifests "$product")" || exit $?
    [[ -n "$selection" ]] || fail "provider product declares no implementations: $product"
    while IFS= read -r manifest; do
        check_implementation_runner "$manifest"
    done <<< "$selection"
done
