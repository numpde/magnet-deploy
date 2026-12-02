#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -eq 1 ]] || fail 'dependency lock requires one action'
readonly action="$1"
[[ "$action" == check || "$action" == write ]] ||
    fail 'dependency lock action must be check or write'
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing dependency lock resolution as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly toml_adapter="$repo_root/scripts/toml-to-bash.py"
readonly product_declaration="$repo_root/products/default/provider-deployment.toml"
readonly lock="$repo_root/requirements.lock"
readonly core_release="$repo_root/dependencies/provider-core-release.json"
readonly core_lock="$repo_root/dependencies/provider-core-api.lock"
readonly compose_file="$repo_root/compose/lock.yml"
readonly dockerfile="$repo_root/containers/lock/Dockerfile"
readonly dockerignore="$repo_root/containers/lock/Dockerfile.dockerignore"
readonly compiler="$repo_root/containers/lock/seed-and-compile.sh"
readonly max_lock_bytes=$((16 * 1024 * 1024))
readonly lock_wait_seconds=600
readonly config_timeout=60s
readonly build_timeout=15m
readonly resolve_timeout=15m
readonly cleanup_timeout=60s

require_repo_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "expected a regular non-symlink repository file: $path"
    [[ "$(realpath -e -- "$path")" == "$repo_root/"* ]] ||
        fail "dependency lock input escapes the repository: $path"
}

toml_lines() {
    local adapter=$1
    shift
    python3 -B -P "$adapter" strings "$@"
}

select_package_intents() {
    local adapter=$1 product=$2 selection manifest
    selection="$(toml_lines "$adapter" "$product" implementation_manifests)" || return
    mapfile -t implementation_manifests <<< "$selection"
    package_intents=(pyproject.toml)
    for manifest in "${implementation_manifests[@]}"; do
        package_intents+=("${manifest%/provider/deployment.toml}/pyproject.toml")
    done
    package_intents+=(products/default/provider/pyproject.toml)
}

declare -a implementation_manifests=() package_intents=()
require_repo_file "$toml_adapter"
require_repo_file "$product_declaration"

validate_checkout_inputs() {
    local path
    require_repo_file "$toml_adapter"
    require_repo_file "$product_declaration"
    for path in "${implementation_manifests[@]}" "${package_intents[@]}"; do
        require_repo_file "$repo_root/$path"
    done
    for path in "$lock" "$core_release" "$core_lock" "$compose_file" "$dockerfile" "$dockerignore" "$compiler"; do
        require_repo_file "$path"
    done
    [[ -s "$lock" ]] || fail "dependency lock is empty: $lock"
    [[ "$(stat -c %s -- "$lock")" -le "$max_lock_bytes" ]] ||
        fail "dependency lock exceeded ${max_lock_bytes} bytes: $lock"
}

validate_checkout_inputs

# Serialize the checkout transaction without inventing a global lock namespace.
# The checkout-qualified Compose project separately owns daemon-global resources.
exec 9<"$repo_root"
flock -x -w "$lock_wait_seconds" 9 ||
    fail "dependency lock is busy after ${lock_wait_seconds}s: $repo_root"
# A queued operation must baseline facts inspected after the previous writer.
validate_checkout_inputs

revision=$(git -C "$repo_root" rev-parse HEAD)
operation=lock
[[ "$action" != check ]] || operation=check
[[ "$action" != candidate ]] || operation=prepare
run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation "$operation" \
    --profile "provider-$action" --engine "$DOCKER_HOST" --revision "$revision" --output lock.json)
stage=''
compose_started=0
publication_committed=0
publish_lock() {
    local digest
    digest=$(sha256sum -- "$rendered")
    printf '{"action":"%s","sha256":"%s"}\n' "$action" "${digest%% *}" > "$run/lock.json"
    python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" complete "$run"
}

cleanup() {
    local status=$?
    local cleanup_failed=0
    trap - EXIT
    if [[ "$compose_started" == 1 ]] && ! stop_compose; then
        printf '%s\n' "dependency lock cleanup failed for Compose project: $project" >&2
        cleanup_failed=1
    fi
    if [[ "$status" == 0 && "$cleanup_failed" == 1 ]]; then
        status=1
    fi
    if (( status != 0 && cleanup_failed == 0 && compose_started == 0 && publication_committed == 0 )); then
        if ! python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status"; then
            printf 'Could not publish the settled lock failure; inspect %s.\n' "$run" >&2
        fi
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf 'Lock operation record: %s\n' "$run" >&2
tmp="$run/inputs"
umask 077
[[ $(stat -c %d -- "$tmp") == $(stat -c %d -- "$(dirname -- "$lock")") ]] || fail 'Cannot publish the lock atomically: tmp and the target lock must share a filesystem.'
readonly snapshot_root="$tmp/snapshots"
mkdir -m 0700 -- "$snapshot_root"
readonly repository_snapshot="$snapshot_root/repository"
readonly lock_snapshot="$snapshot_root/requirements.lock"
readonly requirements_snapshot="$snapshot_root/requirements.in"
readonly rendered="$tmp/requirements.rendered"
readonly compose_snapshot="$snapshot_root/lock.yml"
readonly dockerfile_snapshot="$snapshot_root/Dockerfile"
readonly dockerignore_snapshot="$snapshot_root/Dockerfile.dockerignore"
readonly compiler_snapshot="$snapshot_root/seed-and-compile.sh"
mkdir -m 0700 -- "$repository_snapshot"
transaction_inputs=(scripts/toml-to-bash.py scripts/stage-wheels.py products/default/provider-deployment.toml)
for path in "${transaction_inputs[@]}"; do
    mkdir -p -- "$repository_snapshot/$(dirname -- "$path")"
    cp -- "$repo_root/$path" "$repository_snapshot/$path"
done
readonly snapshot_adapter="$repository_snapshot/scripts/toml-to-bash.py"
readonly snapshot_product="$repository_snapshot/products/default/provider-deployment.toml"
select_package_intents "$snapshot_adapter" "$snapshot_product"
validate_checkout_inputs
transaction_inputs+=("${package_intents[@]}")
transaction_inputs+=(dependencies/provider-core-release.json dependencies/provider-core-api.lock)

snapshot_transaction_inputs() {
    local path
    for path in "${package_intents[@]}" dependencies/provider-core-release.json dependencies/provider-core-api.lock; do
        mkdir -p -- "$repository_snapshot/$(dirname -- "$path")"
        cp -- "$repo_root/$path" "$repository_snapshot/$path"
    done
    cp -- "$lock" "$lock_snapshot"
    cp -- "$compose_file" "$compose_snapshot"
    cp -- "$dockerfile" "$dockerfile_snapshot"
    cp -- "$dockerignore" "$dockerignore_snapshot"
    cp -- "$compiler" "$compiler_snapshot"
}

snapshot_transaction_inputs

revalidate_checkout() {
    local path
    validate_checkout_inputs
    for path in "${transaction_inputs[@]}"; do
        cmp -s -- "$repository_snapshot/$path" "$repo_root/$path" ||
            fail "dependency lock input changed during resolution: $repo_root/$path"
    done
    cmp -s -- "$lock_snapshot" "$lock" ||
        fail "dependency lock input changed during resolution: $lock"
    cmp -s -- "$compose_snapshot" "$compose_file" ||
        fail "dependency lock input changed during resolution: $compose_file"
    cmp -s -- "$dockerfile_snapshot" "$dockerfile" ||
        fail "dependency lock input changed during resolution: $dockerfile"
    cmp -s -- "$dockerignore_snapshot" "$dockerignore" ||
        fail "dependency lock input changed during resolution: $dockerignore"
    cmp -s -- "$compiler_snapshot" "$compiler" ||
        fail "dependency lock input changed during resolution: $compiler"
}

revalidate_checkout

toml_string() {
    python3 -B -P "$snapshot_adapter" string "$@"
}

normalize_distribution_name() {
    local name=${1,,}
    name=${name//[_.]/-}
    while [[ "$name" == *--* ]]; do name=${name//--/-}; done
    printf '%s\n' "$name"
}

collect_project_identities() {
    local path name version
    for path in "${package_intents[@]}"; do
        name="$(toml_string "$repository_snapshot/$path" project name)" || return
        version="$(toml_string "$repository_snapshot/$path" project version)" || return
        local_requirements+=("$(normalize_distribution_name "$name")==$version")
    done
}

is_selected_local_requirement() {
    local requirement=$1 selected name normalized
    name="$(normalize_distribution_name "${1%%==*}")"
    normalized="$name==${requirement#*==}"
    for selected in "${local_requirements[@]}"; do
        [[ "${selected%%==*}" != "$name" ]] || {
            [[ "$normalized" == "$selected" ]] ||
                fail "selected package dependency does not match $selected"
            return 0
        }
    done
    return 1
}

require_exact_pin() {
    local requirement=$1 name=${1%%==*} version=${1#*==}
    [[ "$requirement" == "$name==$version" &&
        "$name" =~ ^[A-Za-z0-9_.-]+$ &&
        "$version" =~ ^[A-Za-z0-9][A-Za-z0-9._+!-]*$ ]] ||
        fail "package dependency is not one exact unconditional pin: $2"
}

emit_project_requirements() {
    local path=$1 group=$2 field=$3 requirement intent_lines
    intent_lines="$(toml_lines "$snapshot_adapter" "$repository_snapshot/$path" "$group" "$field")" || return
    if [[ -n "$intent_lines" ]]; then
        while IFS= read -r requirement; do
            # The shared wheel is captured separately; its API dependencies
            # are fixed by the shared install lock used as constraints.
            [[ "$requirement" != "provider-core[api]==$core_version" ]] || continue
            require_exact_pin "$requirement" "$path"
            is_selected_local_requirement "$requirement" || printf '%s\n' "$requirement"
        done <<< "$intent_lines"
    fi
}

render_requirements_intent() {
    local path
    # Product-local wheels are installed together, so only external package
    # requirements belong in their shared third-party lock.
    for path in "${package_intents[@]}"; do
        emit_project_requirements "$path" project dependencies
        emit_project_requirements "$path" build-system requires
    done | LC_ALL=C sort -u > "$requirements_snapshot"
    [[ -s "$requirements_snapshot" ]] || fail 'selected provider packages have no external requirements'
}

declare -a local_requirements=()
collect_project_identities
# The separately released core wheel is installed from its immutable asset,
# while its dependency constraints participate in this resolver transaction.
core_version="$(python3 -B -P "$repository_snapshot/scripts/stage-wheels.py" verify "$repository_snapshot")"
require_exact_pin "provider-core==$core_version" dependencies/provider-core-release.json
local_requirements+=("provider-core==$core_version")
render_requirements_intent
# These public lock inputs are mounted as individual files into the resolver.
chmod 0644 -- "$requirements_snapshot" "$lock_snapshot" "$repository_snapshot/dependencies/provider-core-api.lock" ||
    fail 'Cannot make the temporary provider lock inputs readable by the resolver. The current lock was not changed.'

read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly project="magnet-deploy-${repo_digest:0:12}-dependency-lock"

dependency_compose() {
    local deadline="$1"
    shift
    local status=0 diagnostic="$run/logs/compose-$1.stderr"
    env \
        LOCK_UID="$(id -u)" \
        LOCK_GID="$(id -g)" \
        DEPENDENCY_LOCK_REQUIREMENTS="$requirements_snapshot" \
        DEPENDENCY_LOCK_CONSTRAINTS="$repository_snapshot/dependencies/provider-core-api.lock" \
        DEPENDENCY_LOCK_SEED="$lock_snapshot" \
        timeout --foreground --kill-after=30s "$deadline" \
        docker compose -p "$project" -f "$compose_file" "$@" 2> "$diagnostic" || status=$?
    cat "$diagnostic" >&2
    return "$status"
}

stop_compose() {
    [[ "$compose_started" == 1 ]] || return 0
    dependency_compose "$cleanup_timeout" down --remove-orphans >/dev/null || return
    compose_started=0
}


dependency_compose "$config_timeout" config --quiet
compose_started=1
dependency_compose "$build_timeout" build dependency-lock-renderer
set +e
dependency_compose "$resolve_timeout" run --rm --no-deps --no-TTY dependency-lock-renderer |
    head -c "$((max_lock_bytes + 1))" > "$rendered"
pipeline_status=("${PIPESTATUS[@]}")
set -e
readonly compose_status="${pipeline_status[0]}"
readonly capture_status="${pipeline_status[1]}"
[[ "$(stat -c %s -- "$rendered")" -le "$max_lock_bytes" ]] ||
    fail "dependency lock renderer exceeded ${max_lock_bytes} bytes"
if [[ "$compose_status" != 0 ]]; then exit "$compose_status"; fi
[[ "$capture_status" == 0 ]] || fail 'failed to capture dependency lock renderer output'

[[ -f "$rendered" && ! -L "$rendered" && -s "$rendered" ]] ||
    fail 'dependency lock renderer did not produce one non-empty regular requirements.lock'
[[ "$(stat -c %s -- "$rendered")" -le "$max_lock_bytes" ]] ||
    fail "dependency lock renderer exceeded ${max_lock_bytes} bytes"
[[ "$(sed -n '2p' "$rendered")" == '#    make provider/lock/write' ]] ||
    fail 'dependency lock renderer did not emit the canonical command header'
revalidate_checkout

# No comparison or publication follows failed daemon cleanup.
stop_compose || fail "dependency lock cleanup failed for Compose project: $project"
revalidate_checkout

if [[ "$action" == check ]]; then
    cmp -- "$lock" "$rendered"
    publish_lock
    exit 0
fi

stage="$tmp/published-lock"
install -m 0644 -- "$rendered" "$stage"
mv -f -- "$stage" "$lock"
publication_committed=1
stage=''
publish_lock
