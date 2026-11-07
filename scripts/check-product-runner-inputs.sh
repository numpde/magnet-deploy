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
source "$repo_root/scripts/operator-input.sh"
source "$repo_root/scripts/provider-product-admission.sh"
declare -A checked_runners=()

check_implementation_runner() {
    local manifest=$1 facts runner checker
    [[ "$manifest" =~ ^models/[a-z0-9][a-z0-9_]*/provider/deployment\.toml$ ]] ||
        fail "provider product contains an unsupported implementation declaration: $manifest"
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

check_product() {
    local product_id=$1 selection manifest
    # Reuse the same product ID and manifest authority as deployment selection.
    admit_provider_product "$repo_root" "$product_id" >/dev/null || return
    selection="$(python3 -B -P "$toml_adapter" strings \
        "$products_root/$product_id/provider-deployment.toml" implementation_manifests)" || return
    [[ -n "$selection" ]] || fail "provider product declares no implementations: $product_id"
    while IFS= read -r manifest; do
        check_implementation_runner "$manifest"
    done <<< "$selection"
}

case $# in
    0)
        [[ -d "$products_root" && ! -L "$products_root" ]] ||
            fail "the repository has no regular products directory"
        products=()
        for product_dir in "$products_root"/*/; do
            product_dir=${product_dir%/}
            [[ ! -L "$product_dir" ]] ||
                fail "provider product directory is a symbolic link: $product_dir"
            products+=("${product_dir##*/}")
        done
        (("${#products[@]}" > 0)) || fail "the repository declares no provider products"
        ;;
    2)
        [[ $1 == --product ]] ||
            fail "usage: check-product-runner-inputs.sh [--product PRODUCT_ID]"
        products=("$2")
        ;;
    *)
        fail "usage: check-product-runner-inputs.sh [--product PRODUCT_ID]"
        ;;
esac
for product_id in "${products[@]}"; do
    check_product "$product_id"
done
