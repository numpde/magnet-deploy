#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own deployable images, disposable composition proofs, and named deployments.
# Make remains the public operator surface and passes one repository-owned
# action.

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

[[ $# -eq 1 ]] ||
    fail 'repository operation dispatcher expects exactly one internal action; use make help for public commands'
readonly action=$1

# Product selection initializes a deployment or selects a build/proof package;
# product-dependent named operations read their persisted targets instead.
# Refuse ambient selection and wrong actions before source or engine effects.
provider_product_selection=default
if [[ "$action" == provider-g01-recovery-check || "$action" == provider-g01-start-replay-check ]]; then
    provider_product_selection=g01_local
fi
if [[ -n "${PRODUCT_INPUT_ORIGIN:-}" && "${PRODUCT_INPUT_ORIGIN}" != undefined ]]; then
    [[ "$action" == provider-build || "$action" == provider-check || "$action" == init ]] || fail \
        'Cannot use PRODUCT: select provider/image/build, provider/test/runtime or provider/deployment/init. Existing deployment operations use the saved product_id.'
    [[ "${PRODUCT_INPUT_ORIGIN}" == 'command line' ]] || fail \
        'Cannot select the provider product from ambient or file-based configuration: supply PRODUCT explicitly on the make command line.'
    [[ -n "${PRODUCT_INPUT:-}" ]] || fail \
        'Cannot select a provider product: supply a declared product_id as PRODUCT on the Make command line.'
    # The existing load_provider_product_declaration authorizes the selected ID
    # against products/<id>/provider-deployment.toml before any build/proof effect.
    provider_product_selection=$PRODUCT_INPUT
fi
readonly provider_product_selection

if [[ -n "${NETWORK_INTERFACE_INPUT_ORIGIN:-}" && "${NETWORK_INTERFACE_INPUT_ORIGIN}" != undefined ]]; then
    fail 'Cannot use NETWORK_INTERFACE here: packages/wheelhouse owns acquisition routing; image builds consume prepared inputs offline.'
fi

reject_command_line_input() {
    local name=$1 origin=$2
    [[ "$origin" != 'command line' ]] ||
        fail "$name is not an input to repository operation '$action'"
}

[[ "$action" == runner-logs ]] ||
    reject_command_line_input IMPLEMENTATION "${IMPLEMENTATION_INPUT_ORIGIN:-}"

reject_non_deployment_inputs() {
    reject_command_line_input RUNNER "${RUNNER_INPUT_ORIGIN:-}"
    reject_command_line_input TARGET "${TARGET_INPUT_ORIGIN:-}"
    reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
}

reject_deployment_and_runner_inputs() {
    reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
    reject_non_deployment_inputs
}

case "$action" in
    init|status|provider-logs|runner-logs|down) reject_non_deployment_inputs ;;
    list|provider-build|image-retire) reject_deployment_and_runner_inputs ;;
    runner-build)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
        reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
        ;;
    runner-check|runner-memory-check)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
        ;;
    provider-check|provider-interpreter-outage-check|provider-g01-recovery-check|provider-g01-start-replay-check) \
        reject_deployment_and_runner_inputs ;;
    config|up)
        reject_command_line_input RUNNER "${RUNNER_INPUT_ORIGIN:-}"
        reject_command_line_input TARGET "${TARGET_INPUT_ORIGIN:-}"
        reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
        ;;
    *) fail "unknown repository operation: $action" ;;
esac

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly deployment_project_prefix=magnet-deploy-provider
readonly provider_stop_grace_seconds=600
readonly operator_uid="$(id -u)"
readonly operator_home="$(getent passwd "$operator_uid" | cut -d: -f6)"
[[ "$operator_home" == /* ]] || fail 'Cannot select provider credentials: the operator account has no absolute home directory.'
readonly operator_gid="$(id -g)"
[[ "$operator_uid" =~ ^(0|[1-9][0-9]*)$ &&
   "$operator_gid" =~ ^(0|[1-9][0-9]*)$ ]] ||
    fail 'operator UID/GID must be non-negative integers'

require_controlled_entry() {
    local path=$1 description=$2 control=$3 facts permissions status=0
    [[ "$control" == owner || "$control" == owner-write ]] ||
        fail "unknown repository entry control policy: $control"
    facts="$(stat -Lc '%u %A' -- "$path")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail "cannot inspect $description: $path"
    permissions=${facts#* }
    [[ "${facts%% *}" == "$operator_uid" ]] ||
        fail "operator does not own $description: $path"
    if [[ "$operator_uid" == 0 || "$control" == owner-write ]]; then
        [[ "${permissions:5:1}" != w && "${permissions:8:1}" != w ]] ||
            fail "$description permits non-owner writes: $path"
    fi
}

require_root_checkout_control() {
    local checkout_path=$repo_root
    while true; do
        require_controlled_entry \
            "$checkout_path" 'repository checkout path' owner-write
        [[ "$checkout_path" == / ]] && break
        checkout_path="$(dirname -- "$checkout_path")"
    done
}

if [[ "$operator_uid" == 0 ]]; then
    require_root_checkout_control
fi

require_source_file() {
    local path=$1
    [[ -f "$path" && ! -L "$path" && "$(realpath -e -- "$path")" == "$path" ]] ||
        fail "expected a regular repository file: $path"
    require_controlled_entry "$path" 'repository file' owner
    if [[ "$operator_uid" == 0 ]]; then
        require_controlled_entry "${path%/*}" 'repository file parent' owner-write
    fi
}

require_source_directory() {
    local path=$1
    [[ -d "$path" && ! -L "$path" && \
        "$(realpath -e -- "$path")" == "$path" ]] ||
        fail "expected a regular repository directory: $path"
    require_controlled_entry "$path" 'repository directory' owner
}

require_source_executable() {
    local path=$1
    require_source_file "$path"
    [[ -x "$path" ]] || fail "expected an executable repository file: $path"
}

readonly operator_input="$repo_root/scripts/operator-input.sh"
require_source_file "$operator_input"
# shellcheck source=scripts/operator-input.sh
source "$operator_input"

readonly image_operation_lock="$repo_root/scripts/image-operation-lock.sh"
case "$action" in
    provider-build|runner-build|config|up|provider-check|provider-interpreter-outage-check|provider-g01-recovery-check|provider-g01-start-replay-check|runner-check|runner-memory-check)
        require_source_file "$image_operation_lock"
        source "$image_operation_lock"
        ;;
esac

readonly product_admission="$repo_root/scripts/provider-product-admission.sh"
require_source_file "$product_admission"
# shellcheck source=scripts/provider-product-admission.sh
source "$product_admission"

readonly provider_teardown_compose="$repo_root/compose/provider-teardown.yml"
readonly provider_compose="$repo_root/compose/provider.yml"
readonly provider_deployment_compose="$repo_root/compose/provider-deployment.yml"
readonly provider_check_compose="$repo_root/compose/provider-check.yml"
readonly provider_product_deployment="$repo_root/products/$provider_product_selection/provider-deployment.toml"
readonly provider_targets_example="${provider_product_deployment%/*}/deployment.toml.example"
readonly toml_to_bash="$repo_root/scripts/toml-to-bash.py"
readonly implementation_manifest_reader="$repo_root/scripts/provider-implementation-manifest.py"
readonly deployment_targets_schema_id=magnet.provider.deployment.targets.v1
declare -a product_implementation_refs=()
declare -A product_implementation_manifest_by_ref=()
declare -A product_runner_ref_by_implementation=()
readonly image_build_inputs="$repo_root/scripts/image-build-inputs.sh"
readonly image_identity_resolver="$repo_root/scripts/resolve-image-identity.sh"
readonly local_image_reference="$repo_root/scripts/local-image-reference.sh"
readonly provider_startup_wait_seconds=120
readonly provider_maximum_shutdown_drain_seconds=330
readonly provider_validation_operation=provider-startup-validation
readonly provider_fixture_init_operation=provider-proof-fixture-init

readonly product_proof_root="$repo_root/products/$provider_product_selection/provider/proof"
readonly product_check_compose="$product_proof_root/provider-check.compose.yml"
provider_product_id=

read_toml_string() {
    local -n toml_output=$1
    local source=$2
    shift 2
    require_source_file "$source"
    toml_output="$(python3 -B -P "$toml_to_bash" string "$source" "$@")" || return
}

read_toml_strings() {
    local -n toml_output=$1
    local source=$2 rendered
    shift 2
    require_source_file "$source"
    rendered="$(python3 -B -P "$toml_to_bash" strings "$source" "$@")" || return
    toml_output=()
    [[ -z "$rendered" ]] || mapfile -t toml_output <<< "$rendered"
}

read_toml_keys() {
    local -n toml_output=$1
    local source=$2 rendered
    shift 2
    require_source_file "$source"
    rendered="$(python3 -B -P "$toml_to_bash" keys "$source" "$@")" || return
    toml_output=()
    [[ -z "$rendered" ]] || mapfile -t toml_output <<< "$rendered"
}

read_implementation_manifest() {
    local -n implementation_output=$1 runner_output=$2
    local manifest=$3 rendered
    require_source_file "$manifest"
    require_source_file "$implementation_manifest_reader"
    rendered="$(
        python3 -B -P "$implementation_manifest_reader" "$manifest"
    )" || return
    local -a facts=()
    mapfile -t facts <<< "$rendered"
    implementation_output=${facts[0]#implementation_ref=}
    runner_output=${facts[1]#runner_ref=}
}

visit_provider_implementations() {
    local callback=$1 key
    shift
    for key in "${product_implementation_refs[@]}"; do
        "$callback" "$key" \
            "${product_implementation_manifest_by_ref[$key]}" "$@" || return
    done
}

visit_runner_backed_implementations() {
    local callback=$1 key runner
    shift
    for key in "${product_implementation_refs[@]}"; do
        runner=${product_runner_ref_by_implementation[$key]}
        [[ -n "$runner" ]] || continue
        "$callback" "$key" "${product_implementation_manifest_by_ref[$key]}" \
            "$runner" "$@" || return
    done
}

implementation_runner_service() {
    local -n service_output=$1
    service_output="runner-$2"
}

implementation_runner_volume() {
    local -n volume_output=$1
    volume_output="runner-session-$2"
}

implementation_binding_config_environment() {
    local -n environment_output=$1
    environment_output="${2^^}_BINDING_CONFIG_PATH"
}

implementation_secret_root_environment() {
    local -n environment_output=$1
    environment_output="${2^^}_SECRET_ROOT"
}

product_declares_runner_volume() {
    local observed=$1 key expected
    for key in "${product_implementation_refs[@]}"; do
        [[ -n "${product_runner_ref_by_implementation[$key]}" ]] || continue
        implementation_runner_volume expected "$key"
        [[ "$observed" != "$expected" ]] || return 0
    done
    return 1
}

retain_product_implementation_manifest() {
    local manifest="$repo_root/$1" key runner
    read_implementation_manifest key runner "$manifest" || return
    [[ -z "${product_implementation_manifest_by_ref[$key]+declared}" ]] ||
        fail "provider product repeats implementation ref: $key"
    if [[ -n "$runner" ]]; then
        local declared_ref
        for declared_ref in "${product_implementation_refs[@]}"; do
            [[ "${product_runner_ref_by_implementation[$declared_ref]}" != "$runner" ]] ||
                fail "provider product repeats runner ref: $runner"
        done
    fi
    product_implementation_refs+=("$key")
    product_implementation_manifest_by_ref[$key]=$manifest
    product_runner_ref_by_implementation[$key]=$runner
}

load_provider_product_identity() {
    require_source_file "$toml_to_bash"
    provider_product_id="$(admit_provider_product "$repo_root" "${1:-$provider_product_selection}")" || return
}

load_provider_product_declaration() {
    local -a manifests=()
    load_provider_product_identity "${1:-$provider_product_selection}" || return
    local declaration="$repo_root/products/$provider_product_id/provider-deployment.toml"
    read_toml_strings manifests \
        "$declaration" implementation_manifests || return
    ((${#manifests[@]} > 0)) ||
        fail 'provider product declaration is empty'
    local manifest
    for manifest in "${manifests[@]}"; do
        retain_product_implementation_manifest "$manifest"
    done
}

load_deployment_product_declaration() {
    local selected_product
    selected_product="$(read_deployment_product "$repo_root" "$1")" || return
    load_provider_product_declaration "$selected_product"
}

require_target_implementation_refs() {
    local source=$1 key runner_count=0
    local -a configured=()
    read_toml_keys configured "$source" implementations || return
    for key in "${product_implementation_refs[@]}"; do
        [[ -z "${product_runner_ref_by_implementation[$key]}" ]] ||
            ((runner_count += 1))
    done
    ((${#configured[@]} == runner_count)) ||
        fail 'deployment targets do not match the runner-backed provider implementations'
    for key in "${configured[@]}"; do
        [[ "$key" =~ ^[a-z][a-z0-9]*(_[a-z0-9]+)*$ && ${#key} -le 128 ]] ||
            fail "deployment targets select a foreign implementation: $key"
        [[ -n "${product_implementation_manifest_by_ref[$key]+declared}" ]] ||
            fail "deployment targets select a foreign implementation: $key"
        [[ -n "${product_runner_ref_by_implementation[$key]}" ]] ||
            fail "deployment targets select an implementation without a runner requirement: $key"
    done
}

require_deployment_targets() {
    local source=$1 selected_schema selected_product
    read_toml_string selected_schema "$source" schema_id || return
    [[ "$selected_schema" == "$deployment_targets_schema_id" ]] ||
        fail 'deployment targets use an unsupported schema'
    read_toml_string selected_product "$source" product_id || return
    [[ "$selected_product" == "$provider_product_id" ]] ||
        fail 'deployment targets select a different provider product'
    require_target_implementation_refs "$source"
}

read_selected_gpu() {
    local -n selected_gpu=$1
    local source=$2 key=$3
    local -a fields=()
    read_toml_keys fields "$source" implementations "$key" || return
    selected_gpu=
    local field
    for field in "${fields[@]}"; do
        [[ "$field" != gpu_device ]] || read_toml_string selected_gpu \
            "$source" implementations "$key" gpu_device || return
    done
}

load_provider_product_proof() {
    load_provider_product_declaration
    require_deployment_targets "$provider_targets_example"
}

read_runner_compose_environments() {
    local -n image_environment_output=$1 gpu_environment_output=$2
    local runner=$3
    local source="$repo_root/models/$runner/magnet_runner_contracts/runner_$runner/identity.py"
    require_source_file "$source"
    local rendered status=0
    rendered="$(python3 -B -P -c \
        'import runpy, sys; values = runpy.run_path(sys.argv[1]); print(values["RUNNER_IMAGE_ENVIRONMENT"]); print(values["RUNNER_GPU_DEVICE_ENVIRONMENT"])' \
        "$source")" || status=$?
    (( status == 0 )) || fail "runner Compose inputs could not be read: $runner"
    local -a environments=()
    mapfile -t environments <<< "$rendered"
    [[ ${#environments[@]} -eq 2 ]] ||
        fail "runner Compose inputs are incomplete: $runner"
    image_environment_output=${environments[0]}
    gpu_environment_output=${environments[1]}
    [[ "$image_environment_output" =~ ^[A-Z][A-Z0-9_]*$ && \
        "$gpu_environment_output" =~ ^[A-Z][A-Z0-9_]*$ ]] ||
        fail "runner Compose inputs are invalid: $runner"
}

read_runner_identity() {
    local -n identity_ref_output=$1 identity_contract_output=$2
    local root=$3 runner=$4
    local source="$root/models/$runner/magnet_runner_contracts/runner_$runner/identity.py"
    require_source_file "$source"
    local rendered status=0
    rendered="$(python3 -B -P -c \
        'import runpy, sys; values = runpy.run_path(sys.argv[1]); print(values["RUNNER_REF"]); print(values["RUNNER_CONTRACT_ID"])' \
        "$source")" || status=$?
    (( status == 0 )) || fail "runner identity could not be read: $runner"
    local -a identity_parts=()
    mapfile -t identity_parts <<< "$rendered"
    [[ ${#identity_parts[@]} -eq 2 && -n "${identity_parts[0]}" && \
        -n "${identity_parts[1]}" ]] ||
        fail "runner identity is incomplete: $runner"
    identity_ref_output=${identity_parts[0]}
    identity_contract_output=${identity_parts[1]}
    [[ "$identity_ref_output" =~ ^[a-z0-9][a-z0-9_]{0,127}$ ]] ||
        fail "runner identity has an invalid runner ref: $runner"
    [[ "$identity_contract_output" =~ ^[a-z][a-z0-9]*([._-][a-z0-9]+)*$ && \
        ${#identity_contract_output} -le 128 ]] ||
        fail "runner identity has an invalid contract id: $runner"
}

read_selected_runner_contract() {
    local -n selected_contract_output=$1
    local runner=$2 declared_runner identity_contract
    read_runner_identity declared_runner identity_contract "$repo_root" "$runner"
    [[ "$declared_runner" == "$runner" ]] ||
        fail "runner identity selects $declared_runner instead of $runner"
    selected_contract_output=$identity_contract
}

append_provider_contract_record() {
    local key=$1 _manifest=$2 records_name=$3 declared_runner selected_contract
    local -n output_records=$records_name
    declared_runner=${product_runner_ref_by_implementation[$key]}
    if [[ -z "$declared_runner" ]]; then
        output_records+=("{\"implementation_ref\":\"$key\"}")
        return 0
    fi
    read_selected_runner_contract selected_contract "$declared_runner" || return
    output_records+=(
        "{\"implementation_ref\":\"$key\",\"runner_contract_id\":\"$selected_contract\",\"runner_ref\":\"$declared_runner\"}"
    )
}

render_provider_contract_inventory() {
    # This checkout projection selects the build argument. The Docker build
    # compares it with the installed PRODUCT before publishing the label.
    local -a records=()
    visit_provider_implementations append_provider_contract_record records
    local joined
    printf -v joined '%s,' "${records[@]}"
    printf '{"implementations":[%s],"product_id":"%s"}' \
        "${joined%,}" "$provider_product_id"
}

require_provider_contract_inventory() {
    local image_id=$1 expected=$2 observed status=0
    observed="$(
        run_bounded 60s docker image inspect --format \
            '{{index .Config.Labels "io.magnet.provider.contract-inventory.v2"}}__end__' \
            "$image_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot inspect the selected provider product contract inventory.'
    [[ "$observed" == "$expected"__end__ ]] || fail \
        'Cannot select the provider image: its product contract inventory does not match the reviewed provider product.'
}

export_runner_compose_inputs() {
    local image_environment=$1 image=$2 gpu_environment=$3 gpu=$4
    export "$image_environment=$image" || return
    unset -v "$gpu_environment" || return
    [[ -z "$gpu" ]] || export "$gpu_environment=$gpu"
}

read_implementation_target() {
    local -n target_output=$1 gpu_output=$2
    local source=$3 key=$4
    read_toml_string \
        target_output "$source" implementations "$key" target || return
    read_selected_gpu gpu_output "$source" "$key" || return
    [[ "$target_output" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail "deployment target for $key is malformed"
}

resolve_preview_runner_image() {
    local -n image_output=$1
    local runner=$2 target=$3 revision=$4 platform=$5 input_id
    input_id="$(
        "$image_build_inputs" id runner "$revision" "$platform" "$runner" "$target"
    )" || return
    image_output="$(
        "$local_image_reference" runner "$input_id" "$runner" "$target"
    )" || return
}

retain_runner_selection() {
    local key=$1 _manifest=$2 runner=$3 source=$4
    local targets_name=$5 gpus_name=$6 target configured
    local -n target_output=$targets_name gpu_output=$gpus_name
    local image_environment gpu_environment
    read_implementation_target target configured "$source" "$key" || return
    read_runner_compose_environments \
        image_environment gpu_environment "$runner"
    target_output[$key]=$target
    gpu_output[$key]="$(select_configured_runner_gpu_device \
        "$runner" "$target" "$gpu_environment" "$configured")" || return
}

resolve_implementation_runner_image() {
    local key=$1 _manifest=$2 runner=$3 targets_name=$4
    local revision=$5 platform=$6 output_name=$7
    local -n targets=$targets_name
    local target=${targets[$key]}
    local input_id tag runner_contract image status=0
    local -n output=$output_name
    input_id="$("$image_build_inputs" id runner \
        "$revision" "$platform" "$runner" "$target")" || return
    tag="$("$local_image_reference" runner \
        "$input_id" "$runner" "$target")" || return
    read_selected_runner_contract runner_contract "$runner" || return
    image="$("$image_identity_resolver" runner "$tag" "$input_id" \
        "$runner" "$runner_contract" "$target")" || status=$?
    (( status == 0 )) || return "$status"
    output[$key]=$image
}

append_runner_compose_files() {
    local -n files=$1
    local runner=$2 target=$3
    local root="$repo_root/models/$runner/runner"
    require_source_file "$root/serve.compose.yml" || return
    require_source_file "$root/targets/$target/serve.compose.yml" || return
    files+=(-f "$root/serve.compose.yml" -f "$root/targets/$target/serve.compose.yml")
}

exit_external_failure() {
    local status=$1
    shift
    printf '%s\n' "$@" >&2 || true
    exit "$status"
}

run_bounded() {
    local deadline=$1
    shift
    timeout --foreground --kill-after=30s "$deadline" "$@"
}

# Callers allocate the destination in private owned storage; this helper only
# freezes already-rendered content.
freeze_compose_snapshot() {
    local path=$1 rendered=$2 status=0
    [[ -n "$rendered" ]] || return 1
    printf '%s\n' "$rendered" > "$path" || status=$?
    (( status == 0 )) || return "$status"
    [[ -s "$path" && -f "$path" && ! -L "$path" ]] || return 1
    chmod 0400 -- "$path"
}

freeze_provider_proof_restart_override() {
    local path=$1 services_name=$2 service status=0
    local -n services=$services_name
    {
        printf 'services:\n'
        for service in "${services[@]}"; do
            printf '  %s:\n    restart: "no"\n' "$service"
        done
    } > "$path" || status=$?
    (( status == 0 )) || return "$status"
    [[ -s "$path" && -f "$path" && ! -L "$path" ]] || return 1
    chmod 0400 -- "$path"
}

freeze_provider_input_file() {
    local source=$1 destination=$2
    [[ -f "$source" && ! -L "$source" ]] ||
        fail "expected a regular provider input file: $source"
    install -m 0600 -- "$source" "$destination"
}

freeze_provider_input_directory() (
    local source=$1 destination=$2 provider_host_uid=$3
    [[ -d "$source" && ! -L "$source" ]] ||
        fail "expected a regular provider input directory: $source"
    install -d -m 0700 -- "$destination" || return
    shopt -s dotglob nullglob
    local entry
    for entry in "$source"/*; do
        if [[ -f "$entry" && ! -L "$entry" ]]; then
            freeze_provider_input_file \
                "$entry" "$destination/${entry##*/}" || return
        elif [[ -d "$entry" && ! -L "$entry" ]]; then
            freeze_provider_input_directory \
                "$entry" "$destination/${entry##*/}" "$provider_host_uid" || return
        else
            fail "provider input tree contains an unsupported entry: $entry"
        fi
    done
    provider_input_apply_directory_acl "$destination" "$provider_host_uid"
)

acquire_runtime_lock() {
    local lock_scope=$1 busy_operation=$2
    local runtime_directory lock_path status=0
    if [[ "$operator_uid" == 0 ]]; then
        runtime_directory=/run/magnet-deploy
        install -d -o 0 -g 0 -m 0700 -- "$runtime_directory" || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        (( status == 0 )) || fail \
            "cannot prepare the private deployment runtime directory: $runtime_directory"
    else
        runtime_directory="${XDG_RUNTIME_DIR:-/run/user/$operator_uid}"
    fi
    [[ "$runtime_directory" == /* && -d "$runtime_directory" && \
        ! -L "$runtime_directory" && \
        "$(stat -Lc '%u %a' -- "$runtime_directory")" == "$operator_uid 700" ]] ||
        fail "expected a same-UID mode-0700 runtime directory: $runtime_directory"

    lock_path="$runtime_directory/$lock_scope.lock"
    if [[ ! -e "$lock_path" && ! -L "$lock_path" ]]; then
        (umask 077; set -o noclobber; : > "$lock_path") 2>/dev/null || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        if (( status != 0 )) && [[ ! -e "$lock_path" && ! -L "$lock_path" ]]; then
            fail "cannot create the runtime operation lock: $lock_path"
        fi
    fi
    [[ -f "$lock_path" && ! -L "$lock_path" && \
        "$(stat -Lc '%u %a' -- "$lock_path")" == "$operator_uid 600" ]] ||
        fail "expected a same-UID mode-0600 runtime operation lock: $lock_path"
    status=0
    exec 9>>"$lock_path"
    flock -x -w 60 9 || status=$?
    case "$status" in
        0) ;;
        1) fail "$busy_operation is busy after 60 seconds" ;;
        130|143) exit "$status" ;;
        *) exit_external_failure "$status" \
            "cannot acquire the runtime operation lock: $lock_path" ;;
    esac
}

run_teardown_compose() {
    local project=$1
    shift
    run_bounded 11m docker compose -p "$project" \
        --project-directory "$repo_root" -f "$provider_teardown_compose" "$@"
}

run_captured_deployment_compose() {
    local deadline=$1 project=$2 composition=$3
    shift 3
    run_bounded "$deadline" docker compose -p "$project" \
        --project-directory "$repo_root" -f "$composition" "$@"
}

compose_inventory_contains() {
    local inventory=$1 expected=$2 observed
    while IFS= read -r observed; do
        [[ "$observed" != "$expected" ]] || return 0
    done <<< "$inventory"
    return 1
}

require_runner_compose_topology() {
    local key=$1 _manifest=$2 _runner=$3 services=$4 volumes=$5
    local service volume
    implementation_runner_service service "$key"
    compose_inventory_contains "$services" "$service" || fail \
        "provider implementation $key has no $service service in the selected Compose topology"
    implementation_runner_volume volume "$key"
    compose_inventory_contains "$volumes" "$volume" || fail \
        "provider implementation $key has no $volume volume in the selected Compose topology"
}

reject_invented_runner_topology() {
    local key=$1 _manifest=$2 services=$3 volumes=$4
    [[ -z "${product_runner_ref_by_implementation[$key]}" ]] || return 0
    local service="runner-$key" volume="runner-session-$key"
    ! compose_inventory_contains "$services" "$service" || fail \
        "runnerless provider implementation $key has an invented $service service"
    ! compose_inventory_contains "$volumes" "$volume" || fail \
        "runnerless provider implementation $key has an invented $volume volume"
}

require_selected_compose_topology() {
    local project=$1 composition=$2 services volumes
    # Manifests select implementations while Compose owns merge keys. Check the
    # effective plan here until one authority directly projects that topology;
    # parsing fragments separately would create a third representation.
    services="$(run_captured_deployment_compose \
        60s "$project" "$composition" config --services)" ||
        exit_external_failure "$?" \
        'Cannot begin provider replacement: Docker Compose could not list the selected services. No existing provider was stopped.'
    volumes="$(run_captured_deployment_compose \
        60s "$project" "$composition" config --volumes)" ||
        exit_external_failure "$?" \
        'Cannot begin provider replacement: Docker Compose could not list the selected volumes. No existing provider was stopped.'
    compose_inventory_contains "$volumes" provider-lifetime || fail \
        'Cannot begin provider replacement: the selected Compose topology has no provider-lifetime volume for shared supervisor ownership. No existing provider was stopped.'
    visit_runner_backed_implementations require_runner_compose_topology \
        "$services" "$volumes" || return
    visit_provider_implementations reject_invented_runner_topology \
        "$services" "$volumes"
}

require_running_service_image() {
    local project=$1 composition=$2 service=$3 expected_image=$4
    local effect_state=$5 deployment=$6
    local inspection_hint="Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    local container_id observed_image status=0
    container_id="$(
        run_captured_deployment_compose 60s "$project" "$composition" \
            ps -q --no-trunc --status running "$service"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit_external_failure "$status" \
            "Cannot verify provider replacement: inspection of the running $service was interrupted." \
            "$effect_state" "$inspection_hint"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot verify provider replacement: Docker Compose could not inspect the running $service." \
        "$effect_state" "$inspection_hint"
    [[ "$container_id" =~ ^[0-9a-f]{64}$ ]] || fail \
        "Cannot verify provider replacement: Docker Compose did not identify exactly one running $service container." \
        "$effect_state" "$inspection_hint"

    status=0
    observed_image="$(
        run_bounded 60s docker inspect --format '{{.Image}}' "$container_id"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit_external_failure "$status" \
            "Cannot verify provider replacement: image inspection for the running $service was interrupted." \
            "$effect_state" "$inspection_hint"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot verify provider replacement: Docker could not inspect the running $service image." \
        "$effect_state" "$inspection_hint"
    [[ "$observed_image" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        "Cannot verify provider replacement: Docker returned a malformed image identity for the running $service." \
        "$effect_state" "$inspection_hint"
    [[ "$observed_image" == "$expected_image" ]] || fail \
        "Cannot verify provider replacement: $service is running ${observed_image:-an unknown image}, but this operation selected $expected_image." \
        "$effect_state" "$inspection_hint"
}

reject_host_package_build_output() {
    local blocked_operation=$1 unchanged_effect=$2 model_root candidate
    local -a residue=()
    for model_root in "$repo_root"/models/*; do
        [[ -d "$model_root" || -L "$model_root" ]] || continue
        for candidate in "$model_root"/build "$model_root"/dist; do
            if [[ -e "$candidate" || -L "$candidate" ]]; then
                residue+=("${candidate#"$repo_root"/}")
            fi
        done
    done
    ((${#residue[@]} == 0)) || fail \
        "Cannot $blocked_operation: host-side Python package output exists. $unchanged_effect" \
        "${residue[@]/#/  residue: }" \
        'Remove the listed paths; model packages are built inside the reviewed container image build.'
}

capture_clean_checkout_revision() {
    local -n captured_revision=$1
    local purpose=$2
    local blocked_operation unchanged_effect
    case "$purpose" in
        provider-build)
            blocked_operation='begin provider image build'
            unchanged_effect='No Docker image build was started.'
            ;;
        runner-proof)
            blocked_operation='prove selected runner inputs'
            unchanged_effect='No runner image build or disposable runner service was started.'
            ;;
        deployment-up)
            blocked_operation='begin provider replacement'
            unchanged_effect='No existing provider was stopped.'
            ;;
        provider-proof)
            blocked_operation='begin provider proof scenario'
            unchanged_effect='No disposable provider or runner service was started.'
            ;;
        *) fail "unknown clean-checkout capture purpose: $purpose" ;;
    esac
    reject_host_package_build_output "$blocked_operation" "$unchanged_effect"
    local revision_before revision_after checkout_status status=0
    revision_before="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot $blocked_operation: Git could not identify the checkout revision. $unchanged_effect"
    [[ "$revision_before" =~ ^[0-9a-f]{40}$ ]] || fail \
        "Cannot $blocked_operation: Git returned a malformed checkout revision. $unchanged_effect"

    status=0
    checkout_status="$(
        git -C "$repo_root" status --porcelain=v1 --untracked-files=all
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot $blocked_operation: Git could not inspect the checkout. $unchanged_effect"

    status=0
    revision_after="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot $blocked_operation: Git could not confirm the checkout revision. $unchanged_effect"
    [[ "$revision_after" == "$revision_before" ]] || fail \
        "Cannot $blocked_operation: the checkout revision changed during admission. $unchanged_effect"
    [[ -z "$checkout_status" ]] || fail \
        "Cannot $blocked_operation: the checkout has uncommitted or untracked changes. $unchanged_effect" \
        'Inspect them with: git status --short'
    captured_revision=$revision_before
}

capture_checked_runner_revision() {
    local -n capture_checked_runner_revision_output=$1
    local runner=$2 target=$3
    local runner_root="$repo_root/models/$runner/runner"
    local target_root="$runner_root/targets/$target"
    local runner_input_check="$runner_root/check-inputs.sh"
    require_source_directory "$runner_root"
    require_source_directory "$target_root"
    require_source_executable "$runner_input_check"

    local proof_revision
    capture_clean_checkout_revision proof_revision runner-proof
    local -r runner_input_check_deadline=10m
    local status=0
    # This proof is noninteractive. Default timeout process-group ownership is
    # intentional: its checksum and Compose children must share the deadline.
    timeout --signal=TERM --kill-after=30s -- "$runner_input_check_deadline" \
        "$runner_input_check" --target "$target" || status=$?
    case "$status" in
        0) ;;
        124) exit_external_failure 124 \
            "Cannot prove selected runner inputs for RUNNER=$runner TARGET=$target: the input check did not complete (status 124, also used when outer deadline $runner_input_check_deadline expires). No runner image build or disposable runner service was started." ;;
        137) exit_external_failure 137 \
            "Cannot prove selected runner inputs for RUNNER=$runner TARGET=$target: the input check was killed before completion. No runner image build or disposable runner service was started." ;;
        130|143) exit "$status" ;;
        *) exit_external_failure "$status" \
            "Cannot prove selected runner inputs for RUNNER=$runner TARGET=$target: the input check did not complete successfully. No runner image build or disposable runner service was started." ;;
    esac

    # The runner-owned proof reads declarations beyond the image manifest. A
    # matching clean revision binds that broader proof to captured inputs.
    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision runner-proof
    [[ "$confirmed_revision" == "$proof_revision" ]] || fail \
        'Cannot prove selected runner inputs: the checkout revision changed while the selected runner inputs were checked.' \
        'No runner image build or disposable runner service was started.' \
        'Rerun the command from the current clean checkout.'
    capture_checked_runner_revision_output=$confirmed_revision
}

image_build_context=''
retain_image_build_context=0

cleanup_image_build_context() {
    local primary_status=$? cleanup_status=0
    trap - EXIT
    if [[ -n "$image_build_context" && "$retain_image_build_context" == selection ]]; then
        printf 'Captured image inputs were retained because worker retirement is uncertain: %s\n' "$image_build_context" >&2
        local worker_id=''
        if [[ -r "$image_build_context/worker.cid" ]]; then
            IFS= read -r worker_id < "$image_build_context/worker.cid" || true
        fi
        if [[ "$worker_id" =~ ^[0-9a-f]{64}$ ]]; then
            printf 'Selection worker container ID: %s\n' "$worker_id" >&2
        else
            printf '%s\n' 'The selection worker container ID was not confirmed.' >&2
        fi
    elif [[ -n "$image_build_context" && "$retain_image_build_context" == stream ]]; then
        printf 'Captured image inputs were retained because stream completion is uncertain: %s\n' "$image_build_context" >&2
    elif [[ -n "$image_build_context" && \
        ( -e "$image_build_context" || -L "$image_build_context" ) ]]; then
        rm -rf -- "$image_build_context" || cleanup_status=$?
        if (( cleanup_status != 0 )); then
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                printf 'Image build-context cleanup was interrupted; the captured context may remain: %s\n' \
                    "$image_build_context" >&2
                primary_status=$cleanup_status
            else
                printf 'Warning: could not remove captured image build context; it may remain: %s\n' \
                    "$image_build_context" >&2
                (( primary_status != 0 )) || primary_status=$cleanup_status
            fi
        fi
    fi
    exit "$primary_status"
}

# An already-admitted Git revision crosses this boundary only as a verified
# local image identity. Private capture state is removed before success is
# reported; failures preserve whether Docker may have changed the local tag.
build_captured_image() {
    hold_image_operation_lock "$repo_root"
    [[ $# -ge 3 ]] || fail 'captured image build received incomplete inputs'
    local component=$1 revision=$2 image_platform=$3
    shift 3
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
        fail 'captured image build received a malformed Git revision'
    local wheelhouse=''
    resolve_wheelhouse_input wheelhouse || exit $?

    local deadline dockerfile rerun runner='' target=''
    local provider_contract_inventory=''
    local runner_ref='' runner_contract=''
    local -a materialize_arguments=(
        "$component" "$revision" "$image_platform"
    )
    local -a reference_arguments resolver_arguments
    local -a component_build_arguments=()
    case "$component" in
        provider)
            [[ $# -eq 0 ]] || fail \
                'provider captured image build accepts no component coordinates'
            deadline=10m
            dockerfile=containers/provider/Dockerfile
            printf -v rerun 'Rerun: make provider/image/build PRODUCT=%s WHEELHOUSE=%q' "$provider_product_selection" "$wheelhouse"
            provider_contract_inventory="$(render_provider_contract_inventory)"
            materialize_arguments+=("$provider_product_selection")
            component_build_arguments=(
                --build-arg \
                "PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"
            )
            ;;
        runner)
            [[ $# -eq 2 ]] || fail \
                'runner captured image build requires RUNNER and TARGET'
            runner=$1
            target=$2
            deadline=6h
            dockerfile="models/$runner/runner/Dockerfile.runner"
            printf -v rerun 'Rerun: make runner/image/build RUNNER=%s TARGET=%s WHEELHOUSE=%q' "$runner" "$target" "$wheelhouse"
            materialize_arguments+=("$runner" "$target")
            ;;
        *) fail "unknown captured image component: $component" ;;
    esac

    local status=0
    image_build_context="$(mktemp -d)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot begin $component image build: a private build context could not be created. No Docker image build was started."
    trap cleanup_image_build_context EXIT

    local source_context=$image_build_context/source
    mkdir -- "$source_context"
    local input_id
    status=0
    input_id="$("$image_build_inputs" materialize-stream \
        "${materialize_arguments[@]}" "$source_context" "$image_build_context/sources.json")" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin $component image build: committed $component inputs could not be captured. No Docker image build was started."
    [[ "$input_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        "Cannot begin $component image build: input capture returned a malformed identity. No Docker image build was started."
    if [[ "$component" == provider ]]; then
        python3 -I -B - "$image_build_context/sources.json" 2>/dev/null <<'PY' || fail \
            'Cannot build the provider image: its captured selection inputs differ from the committed inputs. No image build was started.'
import hashlib, json, os, stat, sys
entries = {item['destination']: item for item in json.load(open(sys.argv[1]))}
for name in ('scripts/provider-wheel-report.py', 'scripts/stage-wheels.py',
             'wheelhouse-tool-release.json', 'dependencies/provider-core-release.json',
             'dependencies/provider-core-api.lock', 'requirements.lock', 'pyproject.toml',
             'containers/provider/Dockerfile',
             *(name.removeprefix('source/') for name in entries
               if name.startswith('source/bootstrap/acquisition/acquisition_tool/installer/'))):
    item = entries['source/' + name]
    descriptor = os.open(item['path'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode)
                or bool(metadata.st_mode & 0o111) != item['executable']
                or hashlib.file_digest(source, 'sha256').hexdigest() != item['sha256']):
            sys.exit(1)
PY
        python3 -I -B -c 'import pathlib,runpy,sys; runpy.run_path(sys.argv[1])["verify_release"](pathlib.Path(sys.argv[2]), native=sys.argv[3] == "runner")' \
            "$source_context/scripts/stage-wheels.py" "$source_context" "$component" >/dev/null 2>&1 || \
            fail "Cannot capture $component image inputs: the source or selected SDK release could not be verified. No image build was started."
        local tool=$image_build_context/wheelhouse-tool.pyz selection_id provider_python_image
        provider_python_image="$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$source_context/$dockerfile")"
        [[ "$provider_python_image" =~ ^docker\.io/library/python:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}$ ]] ||
            fail 'Cannot select provider wheels: the captured Dockerfile must identify one pinned Python base. No image build was started.'
        python3 -I -B "$source_context/scripts/provider-wheel-report.py" tool "$wheelhouse" \
            "$source_context/wheelhouse-tool-release.json" "$tool" || return
        [[ "$wheelhouse" != *','* && "$wheelhouse" != *$'\n'* && "$wheelhouse" != *$'\r'* ]] ||
            fail 'Cannot select provider wheels: WHEELHOUSE cannot contain commas or line breaks for the container mount. No image build was started.'
        retain_image_build_context=stream
        prepare_installer_image "$image_build_context" "source/$dockerfile" \
            "source/bootstrap/acquisition/acquisition_tool/installer" "$image_build_context/installer.id" "$image_platform" || return "$?"
        provider_python_image=$installer_image
        retain_image_build_context=0
        status=0
        retain_image_build_context=selection
        run_bounded 10m docker run --rm --cidfile "$image_build_context/worker.cid" \
            --pull=missing --network=none --read-only \
            --user 65532:65532 --cap-drop=ALL --security-opt=no-new-privileges \
            --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
            --platform "$image_platform" \
            --mount "type=bind,src=$wheelhouse,dst=/pool,readonly" \
            --mount "type=bind,src=$source_context/requirements.lock,dst=/input/requirements.lock,readonly" \
            --mount "type=bind,src=$source_context/dependencies/provider-core-api.lock,dst=/input/dependencies/provider-core-api.lock,readonly" \
            --mount "type=bind,src=$source_context/scripts/provider-wheel-report.py,dst=/input/report.py,readonly" \
            "$provider_python_image" \
            python -I -B /input/report.py > "$image_build_context/report.json" || status=$?
        if (( status != 0 )); then
            exit_external_failure "$status" \
                'Cannot select provider wheels: the offline selection worker did not complete and its retirement is unconfirmed. No application image build was started.' "$rerun"
        fi
        retain_image_build_context=0
        python3 -I -B -S "$tool" report --report "$image_build_context/report.json" \
            --pool /pool --directory .wheelhouse > "$image_build_context/selection.json" || return
        python3 -I -B "$source_context/scripts/provider-wheel-report.py" verify \
            "$source_context" "$image_build_context/selection.json" || return
        selection_id="$(python3 -I -B -S "$tool" identity --manifest "$image_build_context/selection.json")" || return
        [[ "$selection_id" =~ ^[0-9a-f]{64}$ ]] || fail \
            'Cannot identify provider wheels: the shared tool returned an invalid selection identity. No image build was started.'
        component_build_arguments+=(--build-arg "WHEEL_SELECTION_ID=sha256:$selection_id")
    fi
    if [[ "$component" == runner ]]; then
        read_runner_identity runner_ref runner_contract \
            "$source_context" "$runner"
        [[ "$runner_ref" == "$runner" ]] ||
            fail "Cannot begin runner image build: captured identity selects $runner_ref instead of $runner. No Docker image build was started."
        component_build_arguments=(
            --build-arg "RUNNER_REF=$runner_ref"
            --build-arg "RUNNER_CONTRACT_ID=$runner_contract"
            --build-arg "RUNNER_TARGET=$target"
        )
        python3 -I -B - "$image_build_context/sources.json" "$runner" "$target" 2>/dev/null <<'PY' || fail \
            'Cannot build the runner image: its captured selection inputs differ from the committed inputs. No image build was started.'
import hashlib, json, os, stat, sys
entries = {item['destination']: item for item in json.load(open(sys.argv[1]))}
runner, target = sys.argv[2:]
for name in ('scripts/provider-wheel-report.py', 'scripts/runner-wheel-report.py', 'scripts/stage-wheels.py',
             'wheelhouse-tool-release.json', 'dependencies/provider-core-release.json', 'dependencies/provider-core-native.lock',
             f'models/{runner}/runner/Dockerfile.runner', f'models/{runner}/runner/build-requirements.lock',
             f'models/{runner}/runner/targets/{target}/requirements.lock'):
    item = entries[name]
    descriptor = os.open(item['path'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode)
                or bool(metadata.st_mode & 0o111) != item['executable']
                or hashlib.file_digest(source, 'sha256').hexdigest() != item['sha256']):
            sys.exit(1)
PY
        python3 -I -B -c 'import pathlib,runpy,sys; runpy.run_path(sys.argv[1])["verify_release"](pathlib.Path(sys.argv[2]), native=sys.argv[3] == "runner")' \
            "$source_context/scripts/stage-wheels.py" "$source_context" "$component" >/dev/null 2>&1 || \
            fail "Cannot capture $component image inputs: the source or selected SDK release could not be verified. No image build was started."
        local tool=$image_build_context/wheelhouse-tool.pyz selection_id runner_python_image
        runner_python_image="$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$source_context/$dockerfile")"
        [[ "$runner_python_image" =~ ^docker\.io/library/python:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}$ ]] ||
            fail 'Cannot select runner wheels: the captured Dockerfile must identify one pinned Python base. No image build was started.'
        python3 -I -B "$source_context/scripts/provider-wheel-report.py" tool "$wheelhouse" \
            "$source_context/wheelhouse-tool-release.json" "$tool" || return
        [[ "$wheelhouse" != *','* && "$wheelhouse" != *$'\n'* && "$wheelhouse" != *$'\r'* ]] ||
            fail 'Cannot select runner wheels: WHEELHOUSE cannot contain commas or line breaks for the container mount. No image build was started.'
        retain_image_build_context=stream
        prepare_installer_image "$source_context" "$dockerfile" \
            "bootstrap/acquisition/acquisition_tool/installer" "$image_build_context/installer.id" "$image_platform" || return "$?"
        runner_python_image=$installer_image
        retain_image_build_context=0
        status=0
        retain_image_build_context=selection
        run_bounded 10m docker run --rm --cidfile "$image_build_context/worker.cid" \
            --pull=missing --network=none --read-only \
            --user 65532:65532 --cap-drop=ALL --security-opt=no-new-privileges \
            --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
            --platform "$image_platform" \
            --mount "type=bind,src=$wheelhouse,dst=/pool,readonly" \
            --mount "type=bind,src=$source_context/models/$runner/runner/build-requirements.lock,dst=/input/build-requirements.lock,readonly" \
            --mount "type=bind,src=$source_context/models/$runner/runner/targets/$target/requirements.lock,dst=/input/requirements.lock,readonly" \
            --mount "type=bind,src=$source_context/dependencies/provider-core-native.lock,dst=/input/dependencies/provider-core-native.lock,readonly" \
            --mount "type=bind,src=$source_context/scripts/runner-wheel-report.py,dst=/input/report.py,readonly" \
            "$runner_python_image" python -I -B /input/report.py > "$image_build_context/reports.json" || status=$?
        if (( status != 0 )); then
            exit_external_failure "$status" \
                'Cannot select runner wheels: the offline selection worker did not complete and its retirement is unconfirmed. No application image build was started.' "$rerun"
        fi
        retain_image_build_context=0
        python3 -I -B - "$image_build_context/reports.json" "$image_build_context" 2>/dev/null <<'PY' || fail \
            'Cannot select runner wheels: the offline worker returned invalid reports. No image build was started.'
import json, pathlib, sys
reports = json.load(open(sys.argv[1]))
if set(reports) != {'build', 'science', 'sdk'}:
    raise ValueError('unexpected report set')
for name, report in reports.items():
    with open(pathlib.Path(sys.argv[2]) / (name + '.report.json'), 'x') as out:
        json.dump(report, out)
PY
        local antlr_archive
        antlr_archive="$(python3 -I -B - "$source_context" "$runner" "$target" 2>/dev/null <<'PY'
import pathlib, runpy, sys
root = pathlib.Path(sys.argv[1]); runner, target = sys.argv[2:]
requirements = runpy.run_path(str(root / 'scripts/stage-wheels.py'))['requirements']
pins = requirements((root / 'models' / runner / 'runner' / 'targets' / target / 'requirements.lock').read_bytes())
versions = [version for name, version in pins if name == 'antlr4-python3-runtime']
if len(versions) != 1:
    raise ValueError('target must pin one ANTLR source')
print('antlr4-python3-runtime-' + versions[0] + '.tar.gz')
PY
        )" || fail 'Cannot select runner wheels: the target lock must pin one ANTLR source. No image build was started.'
        local profile
        for profile in build science sdk; do
            local -a source_arguments=()
            local wheel_directory=.wheelhouse/science
            [[ "$profile" != sdk ]] || wheel_directory=.wheelhouse/sdk
            [[ "$profile" != science ]] || source_arguments=(--allow-source "$antlr_archive")
            python3 -I -B -S "$tool" report --report "$image_build_context/$profile.report.json" \
                --pool /pool --directory "$wheel_directory" "${source_arguments[@]}" > "$image_build_context/$profile.selection.json" || return
        done
        python3 -I -B - "$image_build_context" 2>/dev/null <<'PY' || fail \
            'Cannot select runner wheels: the offline reports contain conflicting artifacts. No image build was started.'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]); entries = {}
for profile in ('build', 'science', 'sdk'):
    for item in json.load(open(root / (profile + '.selection.json'))):
        key = (item['directory'], item['filename'])
        if key in entries and entries[key] != item:
            raise ValueError('conflicting artifact')
        entries[key] = item
with open(root / 'selection.json', 'x') as out:
    json.dump(list(entries.values()), out, sort_keys=True)
PY
        python3 -I -B "$source_context/scripts/provider-wheel-report.py" verify-native \
            "$source_context" "$image_build_context/selection.json" || return
        selection_id="$(python3 -I -B -S "$tool" identity --manifest "$image_build_context/selection.json")" || return
        [[ "$selection_id" =~ ^[0-9a-f]{64}$ ]] || fail \
            'Cannot identify runner wheels: the shared tool returned an invalid selection identity. No image build was started.'
        component_build_arguments+=(--label "io.magnet.image.wheel-selection-id=sha256:$selection_id")
    fi

    local image_reference
    reference_arguments=("$component" "$input_id")
    if [[ "$component" == runner ]]; then
        reference_arguments+=("$runner" "$target")
    fi
    status=0
    image_reference="$(
        "$local_image_reference" "${reference_arguments[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin $component image build: the local image reference could not be derived. No Docker image build was started."

    local -a captured_build_arguments=(
        --pull=false --network none --platform "$image_platform"
        "${component_build_arguments[@]}"
        --build-arg "SOURCE_REVISION=$revision" --build-arg "IMAGE_INPUT_ID=$input_id"
    )
    status=0
    local built_reference=$image_reference
    local -a pipe_status
    local context_dockerfile=$dockerfile
    [[ "$component" != provider ]] || context_dockerfile="source/$dockerfile"
    retain_image_build_context=stream
    set +e
    python3 -I -B -S "$tool" stream --pool "$wheelhouse" \
        --source-allowlist "$image_build_context/sources.json" \
        --manifest "$image_build_context/selection.json" | \
        run_bounded "$deadline" docker build "${captured_build_arguments[@]}" \
            --iidfile "$image_build_context/image.id" --file "$context_dockerfile" -
    pipe_status=("${PIPESTATUS[@]}")
    set -e
    retain_image_build_context=0
    if (( pipe_status[0] != 0 || pipe_status[1] != 0 )); then
        status=${pipe_status[1]}
        (( status != 0 )) || status=${pipe_status[0]}
    else
        built_reference="$(cat -- "$image_build_context/image.id")" || fail \
            "Cannot confirm the $component image: Docker completed but its image ID could not be read. No image tag was published."
        [[ "$built_reference" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
            "Cannot confirm the $component image: Docker returned an invalid image ID. No image tag was published."
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete $component image build: the wheel stream or Docker build failed (stream status ${pipe_status[0]}, build status ${pipe_status[1]}; outer deadline $deadline) for $image_reference." \
        'An untagged image or build cache may exist locally; no new input tag was published.' \
        "$rerun"

    local image_id
    resolver_arguments=("$component" "$built_reference" "$input_id")
    if [[ "$component" == runner ]]; then
        resolver_arguments+=("$runner_ref" "$runner_contract" "$target")
    fi
    status=0
    image_id="$(
        "$image_identity_resolver" "${resolver_arguments[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot confirm the completed $component image build: the built image did not yield its expected identity." \
        'No new input tag was published.'
    if [[ "$component" == provider ]]; then
        require_provider_contract_inventory \
            "$image_id" "$provider_contract_inventory"
    fi
    if [[ "$component" == provider || "$component" == runner ]]; then
        local observed_selection
        observed_selection="$(run_bounded 60s docker image inspect --format \
            '{{index .Config.Labels "io.magnet.image.wheel-selection-id"}}' "$image_id")" || return
        [[ "$observed_selection" == "sha256:$selection_id" ]] || fail \
            "Cannot confirm the $component image: its wheel selection does not match the verified build inputs."
        status=0
        run_bounded 60s docker tag "$image_id" "$image_reference" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot confirm $component image promotion: the tag may have changed: $image_reference"
        local promoted_id
        resolver_arguments=("$component" "$image_reference" "$input_id")
        [[ "$component" != runner ]] || resolver_arguments+=("$runner_ref" "$runner_contract" "$target")
        promoted_id="$("$image_identity_resolver" "${resolver_arguments[@]}")" || return
        [[ "$promoted_id" == "$image_id" ]] || fail \
            "Cannot confirm $component image promotion: the tag no longer selects the built image: $image_reference"
    fi

    local completed_context=$image_build_context
    image_build_context=''
    trap - EXIT
    status=0
    rm -rf -- "$completed_context" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "The $component image was built and verified, but its captured build context could not be removed and may remain: $completed_context"
    printf 'built and verified %s image=%s revision=%s inputs=%s\n' \
        "$image_reference" "$image_id" "$revision" "$input_id"
}

build_provider_image() {
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin provider image build: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"

    local revision
    capture_clean_checkout_revision revision provider-build
    build_captured_image provider "$revision" "$image_platform"
}

build_runner_image() {
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin runner image build: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"

    local runner target
    resolve_runner_inputs runner target 1 || exit $?
    local build_revision
    capture_checked_runner_revision build_revision "$runner" "$target"
    build_captured_image \
        runner "$build_revision" "$image_platform" "$runner" "$target"
}

# The EXIT trap runs after the action's dynamic local scope has unwound. Keep
# only the effect facts it needs here; selection and composition stay local.
runner_check_project=''
runner_check_snapshot=''
runner_check_service=''
runner_check_cleanup_required=0
runner_check_assertions_passed=0
runner_check_unknown_effect=0
runner_check_preserve_failure=0
runner_check_retirement_attempted=0
runner_check_runner_id=''
runner_check_probe_id=''
runner_check_runner_receipt=''
runner_check_probe_receipt=''
runner_check_volume=''
runner_check_volume_receipt=''
runner_check_client_pid=''
runner_check_reply=''

runner_proof_effect() {
    local deadline=$1 status=0
    shift
    runner_check_signal=0
    trap 'runner_check_signal=129' HUP
    trap 'runner_check_signal=130' INT
    trap 'runner_check_signal=143' TERM
    setsid timeout --signal=TERM --kill-after=5s "$deadline" "$@" > "$runner_check_reply" &
    runner_check_client_pid=$!
    if (( runner_check_signal == 0 )); then
        wait "$runner_check_client_pid" || status=$?
    fi
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    (( runner_check_signal == 0 )) || exit "$runner_check_signal"
    if kill -0 -- "-$runner_check_client_pid" 2>/dev/null; then
        return 1
    fi
    runner_check_client_pid=''
    return "$status"
}

select_runner_proof_volume() {
    local plan=$1 project=$2 runner_service=$3
    python3 -B -P -c '
import json, re, sys
try:
    plan = json.loads(sys.argv[1])
    project, runner = sys.argv[2:]
    volumes = plan["volumes"]
    if len(volumes) != 1:
        raise ValueError()
    logical, volume = next(iter(volumes.items()))
    options = volume["driver_opts"]
    name = volume["name"]
    if (not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", logical)
        or name != project + "_" + logical or volume.get("external", False)
        or volume.get("driver") != "local"
        or set(options) != {"type", "device", "o"}
        or options["type"] != "tmpfs" or options["device"] != "tmpfs"
        or not isinstance(options["o"], str) or not re.fullmatch(r"[A-Za-z0-9_,=.-]+", options["o"])):
        raise ValueError()
    services = plan["services"]
    if set(services) != {runner, "provider-check"}:
        raise ValueError()
    for service in services.values():
        mounts = service.get("volumes", [])
        if (service.get("network_mode") != "none" or len(mounts) != 1
            or mounts[0].get("type") != "volume" or mounts[0].get("source") != logical):
            raise ValueError()
    if services[runner].get("restart") != "no":
        raise ValueError()
    print(logical)
    print(name)
    print(options["o"])
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
' "$plan" "$project" "$runner_service"
}

capture_runner_proof_container() {
    local id=$1 service=$2 image=$3 operation=$4 receipt
    receipt="$(run_bounded 60s docker inspect --format $'{{.Id}}\t{{.Image}}\t{{json .Config.Labels}}\t{{json .Mounts}}\t{{.HostConfig.NetworkMode}}\t{{.HostConfig.RestartPolicy.Name}}' "$id")" || return 1
    printf '%s\n' "$receipt" | python3 -B -P -c '
import json, sys
try:
    expected_id, image, project, service, checkout, operation, volume = sys.argv[1:]
    actual_id, actual_image, label_json, mount_json, network, restart = sys.stdin.read().rstrip("\n").split("\t")
    labels, mounts = json.loads(label_json), json.loads(mount_json)
    if (actual_id != expected_id or actual_image != image or network != "none" or restart != "no"
        or labels.get("com.docker.compose.project") != project
        or labels.get("com.docker.compose.service") != service
        or labels.get("com.docker.compose.project.working_dir") != checkout
        or labels.get("com.docker.compose.oneoff") != "True"
        or labels.get("io.magnet.runner-proof") != operation
        or len(mounts) != 1 or mounts[0].get("Type") != "volume"
        or mounts[0].get("Name") != volume or mounts[0].get("RW") is not True):
        raise ValueError()
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
' "$id" "$image" "$runner_check_project" "$service" "$repo_root" "$operation" "$runner_check_volume" || return 1
    printf '%s\n' "$receipt"
}

capture_runner_proof_volume() {
    local logical=$1 operation=$2 options=$3 receipt
    receipt="$(run_bounded 60s docker volume inspect --format '{{json .}}' "$runner_check_volume")" || return 1
    printf '%s\n' "$receipt" | python3 -B -P -c '
import json, sys
try:
    name, project, logical, operation, options = sys.argv[1:]
    volume = json.load(sys.stdin)
    labels = volume["Labels"]
    if (volume["Name"] != name or volume["Driver"] != "local" or not volume["CreatedAt"]
        or volume["Options"] != {"type": "tmpfs", "device": "tmpfs", "o": options}
        or labels.get("com.docker.compose.project") != project
        or labels.get("com.docker.compose.volume") != logical
        or labels.get("io.magnet.runner-proof") != operation):
        raise ValueError()
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
' "$runner_check_volume" "$runner_check_project" "$logical" "$operation" "$options" || return 1
    printf '%s\n' "$receipt"
}

retire_runner_proof_resources() {
    local receipt borrowers id expected runner_seen=0 probe_seen=0
    (( runner_check_unknown_effect == 0 )) || return 1
    [[ "$runner_check_runner_id" =~ ^[0-9a-f]{64}$ && \
       "$runner_check_probe_id" =~ ^[0-9a-f]{64}$ && \
       "$runner_check_runner_id" != "$runner_check_probe_id" && \
       -n "$runner_check_runner_receipt" && -n "$runner_check_probe_receipt" && \
       -n "$runner_check_volume" && -n "$runner_check_volume_receipt" ]] || return 1
    receipt="$(run_bounded 60s docker volume inspect --format '{{json .}}' "$runner_check_volume")" || return 1
    [[ "$receipt" == "$runner_check_volume_receipt" ]] || return 1
    borrowers="$(run_bounded 60s docker ps -aq --no-trunc --filter "volume=$runner_check_volume")" || return 1
    while IFS= read -r id; do
        [[ -n "$id" ]] || continue
        if [[ "$id" == "$runner_check_runner_id" && "$runner_seen" == 0 ]]; then
            runner_seen=1
        elif [[ "$id" == "$runner_check_probe_id" && "$probe_seen" == 0 ]]; then
            probe_seen=1
        else
            return 1
        fi
    done <<< "$borrowers"
    (( runner_seen && probe_seen )) || return 1
    for id in "$runner_check_probe_id" "$runner_check_runner_id"; do
        if [[ "$id" == "$runner_check_probe_id" ]]; then expected=$runner_check_probe_receipt; else expected=$runner_check_runner_receipt; fi
        receipt="$(run_bounded 60s docker inspect --format $'{{.Id}}\t{{.Image}}\t{{json .Config.Labels}}\t{{json .Mounts}}\t{{.HostConfig.NetworkMode}}\t{{.HostConfig.RestartPolicy.Name}}' "$id")" || return 1
        [[ "$receipt" == "$expected" ]] || return 1
    done
    for id in "$runner_check_probe_id" "$runner_check_runner_id"; do
        runner_check_retirement_attempted=1
        run_bounded 60s docker rm --force "$id" >/dev/null || return 1
    done
    borrowers="$(run_bounded 60s docker ps -aq --no-trunc --filter "volume=$runner_check_volume")" || return 1
    [[ -z "$borrowers" ]] || return 1
    receipt="$(run_bounded 60s docker volume inspect --format '{{json .}}' "$runner_check_volume")" || return 1
    [[ "$receipt" == "$runner_check_volume_receipt" ]] || return 1
    runner_check_retirement_attempted=1
    run_bounded 60s docker volume rm "$runner_check_volume" >/dev/null || return 1
    receipt="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || return 1
    ! compose_inventory_contains "$receipt" "$runner_check_volume"
}

derive_disposable_proof_scope() {
    local -n derive_disposable_proof_project_output=$1
    local -n derive_disposable_proof_lock_output=$2
    local role=$3 runner=$4 target=$5
    [[ "$role" == runner || "$role" == provider ]] ||
        fail "unknown disposable proof role: $role"

    local identity_record checkout_key target_key
    identity_record="$(printf '%s' "$repo_root" | sha256sum)"
    [[ "$identity_record" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]-$ ]] ||
        fail 'Cannot identify this checkout for a disposable proof: sha256sum returned a malformed identity.'
    checkout_key=${BASH_REMATCH[1]:0:12}
    identity_record="$(printf '%s/%s' "$runner" "$target" | sha256sum)"
    [[ "$identity_record" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]-$ ]] ||
        fail 'Cannot identify the selected runner for a disposable proof: sha256sum returned a malformed identity.'
    target_key=${BASH_REMATCH[1]:0:12}

    derive_disposable_proof_project_output="magnet-deploy-$checkout_key-$role-$target_key-check"
    # Projects include checkout and role for cleanup isolation. The lock omits
    # both so proofs from any checkout or role cannot claim one target together.
    derive_disposable_proof_lock_output="magnet-deploy-runner-$target_key-check"
}

run_runner_check_compose() {
    local deadline=$1
    shift
    run_bounded "$deadline" docker compose \
        -p "$runner_check_project" \
        --project-directory "$repo_root" \
        -f "$runner_check_snapshot" "$@"
}

select_runner_check_service() {
    local inventory=$1 candidate=${1#provider-check$'\n'}
    if [[ "$candidate" == "$inventory" ]]; then
        candidate=${inventory%$'\n'provider-check}
    fi
    [[ "$candidate" != "$inventory" && \
        "$candidate" =~ ^[a-z0-9][a-z0-9-]*$ ]] || fail \
        'Cannot begin runner proof: the selected composition must contain exactly one safe runner service and provider-check.'
    printf '%s\n' "$candidate"
}

cleanup_runner_check() {
    local primary_status=$? cleanup_status=0 attempts
    trap - EXIT
    trap '' HUP INT TERM
    if [[ -n "$runner_check_client_pid" ]]; then
        kill -TERM -- "-$runner_check_client_pid" 2>/dev/null || :
        kill -TERM "$runner_check_client_pid" 2>/dev/null || :
        for ((attempts=0; attempts<50; attempts++)); do
            kill -0 -- "-$runner_check_client_pid" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL -- "-$runner_check_client_pid" 2>/dev/null || :
        for ((attempts=0; attempts<20; attempts++)); do
            kill -0 -- "-$runner_check_client_pid" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 -- "-$runner_check_client_pid" 2>/dev/null || kill -0 "$runner_check_client_pid" 2>/dev/null; then
            printf 'Runner proof client process group %s was interrupted; its retirement is not confirmed.\n' "$runner_check_client_pid" >&2
        else
            wait "$runner_check_client_pid" 2>/dev/null || :
            printf 'Runner proof client process group %s stopped; its Docker effect remains uncertain.\n' "$runner_check_client_pid" >&2
        fi
        runner_check_unknown_effect=1
    fi
    if (( primary_status != 0 && runner_check_unknown_effect == 0 )) && \
        [[ -n "$runner_check_runner_id" && -n "$runner_check_probe_id" ]]; then
        runner_check_preserve_failure=1
    fi
    if (( runner_check_cleanup_required )); then
        if (( runner_check_preserve_failure )); then
            cleanup_status=1
        else
            retire_runner_proof_resources || cleanup_status=$?
        fi
        if (( cleanup_status != 0 )); then
            if (( runner_check_retirement_attempted )); then
                printf '%s\n' 'Runner proof cleanup is incomplete; some recorded resources may already have been removed.' >&2
            elif (( runner_check_preserve_failure )); then
                printf '%s\n' 'Runner proof cleanup did not remove the recorded resources; inspect their current state.' >&2
            else
                printf 'Cannot confirm runner proof cleanup for project %s; resources were retained where ownership or retirement was uncertain.\n' "$runner_check_project" >&2
            fi
            printf '%s\n' \
                "Runner: ${runner_check_runner_id:-unknown}; probe: ${runner_check_probe_id:-unknown}; volume: ${runner_check_volume:-unknown}." \
                "Frozen plan: ${runner_check_snapshot:-unknown}; last client reply: ${runner_check_reply:-unknown}." \
                'Inspect these resources before removing them; no project-wide cleanup was attempted.' >&2
            (( primary_status != 0 )) || primary_status=1
        fi
    fi
    if (( cleanup_status == 0 )) && [[ -n "$runner_check_snapshot" ]]; then
        rm -f -- "$runner_check_snapshot" || {
            printf 'Cannot remove the frozen runner proof plan: %s\n' "$runner_check_snapshot" >&2
            (( primary_status != 0 )) || primary_status=1
        }
    fi
    if (( cleanup_status == 0 )) && [[ -n "$runner_check_reply" ]]; then
        rm -f -- "$runner_check_reply" || (( primary_status != 0 )) || primary_status=1
    fi
    exit "$primary_status"
}

run_runner_check() {
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin runner proof: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"

    local runner target
    resolve_runner_inputs runner target 1 || exit $?
    local runner_image_environment gpu_device_environment
    read_runner_compose_environments \
        runner_image_environment gpu_device_environment "$runner"
    local runner_root="$repo_root/models/$runner/runner"
    local shared_compose="$runner_root/serve.compose.yml"
    local target_compose="$runner_root/targets/$target/serve.compose.yml"
    local check_compose="$runner_root/serve-check.compose.yml"
    require_source_file "$shared_compose"
    require_source_file "$target_compose"
    require_source_file "$check_compose"

    local checked_revision
    capture_checked_runner_revision checked_revision "$runner" "$target"
    local runner_input_id status=0
    runner_input_id="$(
        "$image_build_inputs" id runner "$checked_revision" \
            "$image_platform" "$runner" "$target"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin runner proof for RUNNER=$runner TARGET=$target: committed runner inputs could not be identified." \
        'No disposable runner service was started.'
    local runner_contract runner_image_ref exact_runner_image
    read_selected_runner_contract runner_contract "$runner"
    runner_image_ref="$(
        "$local_image_reference" runner "$runner_input_id" "$runner" "$target"
    )"
    status=0
    exact_runner_image="$(
        "$image_identity_resolver" runner "$runner_image_ref" \
            "$runner_input_id" "$runner" "$runner_contract" "$target"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin runner proof: the exact prebuilt image for RUNNER=$runner TARGET=$target could not be selected." \
        "Build it with: make runner/image/build RUNNER=$runner TARGET=$target" \
        'No disposable runner service was started.'
    local -r probe_image_ref=magnet-deploy/python-unit-test:local
    local exact_probe_image
    status=0
    exact_probe_image="$(
        run_bounded 60s docker image inspect --format '{{.Id}}' "$probe_image_ref"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin runner proof: the reviewed probe image $probe_image_ref is unavailable." \
        'Prepare it with: make check/test-image' \
        'No disposable runner service was started.'
    [[ "$exact_probe_image" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        'Cannot begin runner proof: Docker returned a malformed probe image identity.' \
        'No disposable runner service was started.'

    export IMAGE_PLATFORM="$image_platform"
    export RUNNER_CHECK_IMAGE_REF="$exact_probe_image"
    local gpu_device=''
    status=0
    resolve_runner_gpu_device gpu_device "$shared_compose" "$target_compose" \
        "$gpu_device_environment" "${GPU_DEVICE_INPUT_ORIGIN:-}" \
        "${GPU_DEVICE_INPUT:-}" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin runner proof: Docker Compose could not inspect the selected runner inputs.' \
        'No disposable runner service was started.'
    export_runner_compose_inputs "$runner_image_environment" \
        "$exact_runner_image" "$gpu_device_environment" "$gpu_device"

    local check_lock
    derive_disposable_proof_scope \
        runner_check_project check_lock runner "$runner" "$target"
    acquire_runtime_lock \
        "$check_lock" \
        "runner proof for RUNNER=$runner TARGET=$target"
    local operation
    operation=$(cat /proc/sys/kernel/random/uuid)
    [[ "$operation" =~ ^[0-9a-f-]{36}$ ]] || fail \
        'Cannot begin runner proof: a unique operation identity could not be obtained. No proof resource was created.'
    runner_check_project="$runner_check_project-${operation//-/}"

    local rendered_compose
    status=0
    rendered_compose="$(
        run_bounded 60s docker compose \
            -p "$runner_check_project" \
            --project-directory "$repo_root" \
            -f "$shared_compose" -f "$target_compose" -f "$check_compose" \
            config
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin runner proof: Docker Compose could not render the disposable composition.' \
        'No disposable runner service was started.'
    [[ -n "$rendered_compose" ]] || fail \
        'Cannot begin runner proof: Docker Compose returned an empty disposable composition.' \
        'No disposable runner service was started.'
    local runtime_directory=${XDG_RUNTIME_DIR:-/run/user/$operator_uid}
    [[ "$operator_uid" != 0 ]] || runtime_directory=/run/magnet-deploy
    runner_check_snapshot="$(
        umask 077
        mktemp "$runtime_directory/.magnet-runner-check.XXXXXX.yml"
    )" || fail \
        'Cannot begin runner proof: a private Compose snapshot could not be created.' \
        'No disposable runner service was started.'
    trap cleanup_runner_check EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    runner_check_reply="$(umask 077; mktemp "$runtime_directory/.magnet-runner-reply.XXXXXX")" || fail \
        'Cannot begin runner proof: a private operation receipt could not be created.'
    status=0
    freeze_compose_snapshot "$runner_check_snapshot" "$rendered_compose" || \
        status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin runner proof: the private Compose snapshot could not be frozen as one nonempty read-only regular file.' \
        'No disposable runner service was started.'

    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision runner-proof
    [[ "$confirmed_revision" == "$checked_revision" ]] || fail \
        'Cannot begin runner proof: the checkout revision changed after the selected composition was rendered.' \
        'No disposable runner service was started.' \
        'Rerun the command from the current clean checkout.'

    # The selected runner declaration owns its Compose service name. The
    # harness contributes only provider-check, so the remaining service is it.
    local service_inventory
    status=0
    service_inventory="$(
        run_runner_check_compose 60s config --services
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin runner proof: Docker Compose could not list the selected services.' \
        'No disposable runner service was started.'
    runner_check_service="$(select_runner_check_service "$service_inventory")"

    local plan volume_selection inventory logical options runner_container probe_status
    plan="$(run_runner_check_compose 60s config --format json)" || fail \
        'Cannot begin runner proof: the frozen composition could not be inspected. No proof resource was created.'
    volume_selection="$(select_runner_proof_volume "$plan" "$runner_check_project" "$runner_check_service")" || fail \
        'Cannot begin runner proof: the frozen composition does not declare one isolated shared tmpfs volume. No proof resource was created.'
    local -a volume_fields=()
    mapfile -t volume_fields <<< "$volume_selection"
    [[ ${#volume_fields[@]} == 3 ]] || fail 'Cannot begin runner proof: the volume plan was incomplete. No proof resource was created.'
    logical=${volume_fields[0]} runner_check_volume=${volume_fields[1]} options=${volume_fields[2]}
    inventory="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || fail \
        'Cannot begin runner proof: Docker could not inspect existing volumes. No proof resource was created.'
    ! compose_inventory_contains "$inventory" "$runner_check_volume" || fail \
        'Cannot begin runner proof: its unique volume name is already in use. No proof resource was created.'
    inventory="$(run_bounded 60s docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$runner_check_project")" || fail \
        'Cannot begin runner proof: Docker could not inspect existing containers. No proof resource was created.'
    [[ -z "$inventory" ]] || fail 'Cannot begin runner proof: its unique project already has containers. No proof resource was created.'

    runner_check_cleanup_required=1
    runner_check_unknown_effect=1
    runner_proof_effect 60s docker volume create --driver local \
        --label "com.docker.compose.project=$runner_check_project" \
        --label "com.docker.compose.volume=$logical" --label "io.magnet.runner-proof=$operation" \
        --opt type=tmpfs --opt device=tmpfs --opt "o=$options" "$runner_check_volume" || fail \
        'Cannot create the runner proof volume: its creation outcome is uncertain.'
    [[ "$(<"$runner_check_reply")" == "$runner_check_volume" ]] || fail \
        'Cannot identify the runner proof volume: Docker returned an unexpected creation receipt.'
    runner_check_volume_receipt="$(capture_runner_proof_volume "$logical" "$operation" "$options")" || fail \
        'Cannot confirm the runner proof volume: its ownership or settings are uncertain.'
    runner_check_unknown_effect=0

    runner_check_unknown_effect=1
    runner_proof_effect 3m docker compose -p "$runner_check_project" --project-directory "$repo_root" \
        -f "$runner_check_snapshot" run -d --no-deps --no-TTY --pull never \
        --label "io.magnet.runner-proof=$operation" "$runner_check_service" || fail \
        'Cannot start the runner proof container: its creation outcome is uncertain.'
    runner_check_runner_id="$(<"$runner_check_reply")"
    [[ "$runner_check_runner_id" =~ ^[0-9a-f]{64}$ ]] || fail \
        'Cannot identify the runner proof container: its creation receipt is invalid.'
    runner_check_runner_receipt="$(capture_runner_proof_container "$runner_check_runner_id" "$runner_check_service" "$exact_runner_image" "$operation")" || fail \
        'Cannot confirm the runner proof container: its ownership or configuration is uncertain.'
    runner_check_unknown_effect=0
    runner_container=$runner_check_runner_id

    runner_check_unknown_effect=1
    runner_proof_effect 3m docker compose -p "$runner_check_project" --project-directory "$repo_root" \
        -f "$runner_check_snapshot" run -d --no-deps --no-TTY --pull never \
        --label "io.magnet.runner-proof=$operation" provider-check || fail \
        'Cannot start the provider-side runner probe: its creation outcome is uncertain.'
    runner_check_probe_id="$(<"$runner_check_reply")"
    [[ "$runner_check_probe_id" =~ ^[0-9a-f]{64}$ ]] || fail \
        'Cannot identify the provider-side runner probe: its creation receipt is invalid.'
    runner_check_probe_receipt="$(capture_runner_proof_container "$runner_check_probe_id" provider-check "$exact_probe_image" "$operation")" || fail \
        'Cannot confirm the provider-side runner probe: its ownership or configuration is uncertain.'
    runner_check_unknown_effect=0
    runner_check_unknown_effect=1
    runner_proof_effect 10m docker wait "$runner_check_probe_id" || fail \
        'Cannot complete runner proof: the provider-side probe outcome is uncertain.'
    probe_status="$(<"$runner_check_reply")"
    [[ "$probe_status" =~ ^[0-9]+$ ]] || fail 'Cannot complete runner proof: the provider-side probe returned an invalid exit status.'
    runner_check_unknown_effect=0
    run_bounded 60s docker logs "$runner_check_probe_id" || fail \
        'Cannot complete runner proof: the provider-side probe output could not be read; its resources were retained.'
    if (( probe_status != 0 )); then
        runner_check_preserve_failure=1
        exit_external_failure "$probe_status" \
            "Cannot complete runner proof: the provider-side probe exited with status $probe_status; cleanup will leave its resources for inspection."
    fi
    local runner_exit_status
    local retirement_deadline=$((SECONDS + 30)) retirement_observed=0 runner_logs operation
    while (( SECONDS < retirement_deadline )); do
        status=0
        runner_logs="$(run_bounded 5s docker logs --tail 80 "$runner_container" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete runner proof: bounded child-retirement logs could not be read.'
        operation="$(runner_child_operation "$runner_logs")" || operation=''
        if [[ -n "$operation" ]] && runner_child_retirement_returncode "$operation" "$runner_logs" >/dev/null; then
            retirement_observed=1
            break
        fi
        sleep 1
    done
    (( retirement_observed )) || fail \
        'Cannot complete runner proof: the successful provider probe was not followed by the latest native child retirement within 30 seconds.'
    if [[ "$action" == runner-memory-check ]]; then
        local peak_memory_bytes
        status=0
        peak_memory_bytes="$(
            run_bounded 5s docker exec "$runner_container" cat /sys/fs/cgroup/memory.peak
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot measure runner cgroup peak memory: Linux cgroup memory.peak could not be read after child retirement.'
        printf 'Runner cgroup peak memory: RUNNER=%s TARGET=%s bytes=%s image=%s scope=cold-load-and-composition-proof\n' \
            "$runner" "$target" "$peak_memory_bytes" "$exact_runner_image"
    fi
    status=0
    run_bounded 45s docker stop --time 30 "$runner_container" >/dev/null || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete runner proof: the supervisor stop was not confirmed (status $status); it may have stopped or may still be stopping."
    status=0
    runner_exit_status="$(run_bounded 30s docker wait "$runner_container")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete runner proof: the provider probe closed, but the runner terminal status was not observed within 30 seconds.'
    [[ "$runner_exit_status" == 0 ]] || fail \
        "Cannot complete runner proof: the supervisor returned $runner_exit_status after acknowledged child retirement and explicit stop; expected status 0."
    runner_check_assertions_passed=1
    retire_runner_proof_resources || fail \
        'Cannot complete runner proof: exact resource retirement could not be confirmed.'
    runner_check_cleanup_required=0
    status=0
    rm -f -- "$runner_check_snapshot" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete runner proof: runtime assertions passed, but the private Compose snapshot could not be removed: $runner_check_snapshot"
    runner_check_snapshot=''
    rm -f -- "$runner_check_reply" || fail 'Cannot complete runner proof: its private receipt file could not be removed.'
    runner_check_reply=''
    trap - EXIT
    trap - HUP INT TERM
    printf 'Runner composition proved: RUNNER=%s TARGET=%s image=%s\n' \
        "$runner" "$target" "$exact_runner_image"
}

# The deterministic name makes interrupted initialization discoverable; only
# the complete proof receipt authorizes removal.
reconcile_owned_provider_fixture_init_container() {
    local project=$1 container_name=$2 record status=0
    record="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "name=^/${container_name}$" \
            --format '{{.ID}}\t{{.Names}}\t{{.Label "io.magnet.checkout"}}\t{{.Label "io.magnet.proof-project"}}\t{{.Label "io.magnet.operation"}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        return "$status"
    fi
    if (( status != 0 )); then
        printf 'Docker could not inspect reserved provider fixture-init container %s.\n' \
            "$container_name" >&2
        return "$status"
    fi
    [[ -n "$record" ]] || return 0

    local container_id observed_name checkout observed_project operation extra
    IFS=$'\t' read -r container_id observed_name checkout observed_project \
        operation extra <<< "$record"
    if [[ "$record" == *$'\n'* || \
        ! "$container_id" =~ ^[0-9a-f]{64}$ || \
        "$observed_name" != "$container_name" || \
        "$checkout" != "$repo_root" || \
        "$observed_project" != "$project" || \
        "$operation" != "$provider_fixture_init_operation" || \
        -n "${extra:-}" ]]; then
        printf '%s\n' \
            "Reserved provider fixture-init name $container_name is occupied by foreign or malformed state; no container was removed." >&2
        return 2
    fi

    local removal_status=0
    run_bounded 60s docker rm -f "$container_id" >/dev/null || \
        removal_status=$?
    if (( removal_status == 130 || removal_status == 143 )); then
        return "$removal_status"
    fi

    local remaining
    status=0
    remaining="$(
        run_bounded 60s docker ps -aq --no-trunc \
            --filter "name=^/${container_name}$"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        return "$status"
    fi
    if (( status != 0 )); then
        printf 'Docker could not confirm removal of reserved provider fixture-init container %s.\n' \
            "$container_name" >&2
        return "$status"
    fi
    if [[ -n "$remaining" ]]; then
        (( removal_status != 0 )) || removal_status=2
        printf 'Reserved provider fixture-init container %s remains after removal was requested.\n' \
            "$container_name" >&2
        return "$removal_status"
    fi
}

verify_provider_proof_runner_inputs() {
    local key=$1 _manifest=$2 runner=$3 targets_name=$4 revision=$5
    local -n targets=$targets_name
    local observed_revision
    capture_checked_runner_revision \
        observed_revision "$runner" "${targets[$key]}" || return
    [[ "$observed_revision" == "$revision" ]] || fail \
        'Cannot begin provider proof: a runner input check selected a different checkout revision.'
}

append_provider_proof_binding() {
    local key=$1 manifest=$2 fixture=$3 files_name=$4
    local binding_environment secret_environment
    local -n files=$files_name
    implementation_binding_config_environment binding_environment "$key"
    implementation_secret_root_environment secret_environment "$key"
    export "$binding_environment=$fixture/implementations/$key.toml" || return
    export "$secret_environment=$fixture/secrets/$key" || return
    local contribution="${manifest%/*}/provider.compose.yml"
    require_source_file "$contribution" || return
    files+=(-f "$contribution")
}

runner_child_operation() {
    local logs=$1 operation='' line
    local started='event=child_started operation=([0-9a-f]{32}) pid=[0-9]+$'
    while IFS= read -r line; do
        if [[ "$line" =~ $started ]]; then
            operation=${BASH_REMATCH[1]}
        fi
    done <<< "$logs"
    [[ -n "$operation" ]] || return 1
    printf '%s\n' "$operation"
}

g01_fault_child_operation() {
    local logs=$1 operation='' native_operation='' line
    local started='event=child_started operation=([0-9a-f]{32}) pid=[0-9]+$'
    [[ "$logs" != *private-g01-projection-fault* ]] || return 1
    while IFS= read -r line; do
        if [[ "$line" =~ $started ]]; then
            operation=${BASH_REMATCH[1]}
        elif [[ "$line" == *event=native_prediction_returned* ]]; then
            native_operation=$operation
        elif [[ -n "$operation" && "$native_operation" == "$operation" && \
            "$line" == *phase=projection*error_type=ServingExecutionError*'a predicted value is not a number (NaN) or is infinite'* ]]; then
            printf '%s\n' "$operation"
            return 0
        fi
    done <<< "$logs"
    return 1
}

runner_child_retirement_returncode() {
    local operation=$1 logs=$2 line
    local retired='event=child_retired operation=([0-9a-f]{32}) returncode=(-?[0-9]+) reason=(exited|owner_lost|shutdown|deadline)$'
    while IFS= read -r line; do
        if [[ "$line" =~ $retired && "${BASH_REMATCH[1]}" == "$operation" ]]; then
            printf '%s\n' "${BASH_REMATCH[2]}"
            return 0
        fi
    done <<< "$logs"
    return 1
}

verify_runner_provider_retirement() {
    local role=$1 operation=$2 runner_logs=$3 provider_logs=$4 returncode line
    local receipt="provider_event='runner_child_retirement_confirmed'; runner_role='([a-z0-9][a-z0-9_]{0,127})'; operation='([0-9a-f]{32})'; returncode=(-?[0-9]+); scratch_released=True$"
    [[ "$runner_logs" != *private-g01-projection-fault* && \
        "$provider_logs" != *private-g01-projection-fault* ]] || return 1
    returncode="$(runner_child_retirement_returncode "$operation" "$runner_logs")" || return 1
    while IFS= read -r line; do
        if [[ "$line" =~ $receipt && "${BASH_REMATCH[1]}" == "$role" && \
            "${BASH_REMATCH[2]}" == "$operation" && "${BASH_REMATCH[3]}" == "$returncode" ]]; then
            return 0
        fi
    done <<< "$provider_logs"
    return 1
}

wait_runner_provider_retirement() {
    local runner_container=$1 provider_container=$2 role=$3 selector=$4 seconds=$5
    local deadline=$((SECONDS + seconds)) runner_logs provider_logs operation status
    while (( SECONDS < deadline )); do
        status=0
        runner_logs="$(run_bounded 5s docker logs --tail 80 "$runner_container" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot observe runner child retirement: bounded logs from the exact runner container could not be read.'
        status=0
        provider_logs="$(run_bounded 5s docker logs --tail 80 "$provider_container" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot observe runner child retirement: bounded logs from the exact provider container could not be read.'
        [[ "$runner_logs" != *private-g01-projection-fault* && \
            "$provider_logs" != *private-g01-projection-fault* ]] || fail \
            'Cannot complete provider proof: a participant log disclosed the private fault sentinel.'
        if [[ "$selector" == fault ]]; then
            operation="$(g01_fault_child_operation "$runner_logs")" || operation=''
        else
            operation="$(runner_child_operation "$runner_logs")" || operation=''
        fi
        if [[ -n "$operation" ]] && verify_runner_provider_retirement "$role" "$operation" "$runner_logs" "$provider_logs"; then
            printf 'Runner child retirement acknowledged: role=%s operation=%s.\n' "$role" "$operation"
            return 0
        fi
        sleep 1
    done
    fail 'Cannot continue provider proof: correlated native child retirement and provider scratch-release acknowledgment were not observed within the bounded wait; captured logs were not published.'
}

verify_g01_prediction_count() {
    local expected=$1 logs=$2 count=0 line
    while IFS= read -r line; do
        if [[ "$line" == *event=request_received* ]]; then
            count=$((count + 1))
        fi
    done <<< "$logs"
    [[ "$count" == "$expected" ]] || fail \
        "Cannot complete G01 provider proof: the exact runner recorded $count prediction requests; expected $expected. Captured logs were not published."
}

render_provider_proof_compose() {
    local scenario=$1 project=$2
    shift 2
    run_bounded 60s docker compose -p "$project" \
        --project-directory "$repo_root" "$@" config
}

run_provider_check() (
    [[ $# -eq 1 ]] || fail \
        'provider proof requires exactly one repository-owned scenario'
    local scenario=$1
    [[ "$scenario" == nominal || "$scenario" == interpreter-outage || "$scenario" == g01-recovery || "$scenario" == g01-start-replay ]] ||
        fail "unknown provider proof scenario: $scenario"
    [[ "$scenario" != g01-recovery || "$provider_product_selection" == g01_local ]] ||
        fail 'Cannot begin G01 recovery proof: this scenario requires the repository-owned g01_local product.'
    [[ "$scenario" != g01-start-replay || "$provider_product_selection" == g01_local ]] ||
        fail 'Cannot begin G01 start replay proof: this scenario requires the repository-owned g01_local product.'
    local -r interpreter_outage_observation_seconds=120
    local -r proof_fixture="/reviewed-root/products/$provider_product_selection/provider/proof/provider_process_fixture.py"

    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin provider proof: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"
    require_source_file "$provider_compose"
    require_source_file "$provider_check_compose"
    require_source_file "$product_check_compose"

    local revision
    capture_clean_checkout_revision revision provider-proof
    declare -A selected_targets=() selected_gpus=() runner_images=()
    local status=0
    visit_runner_backed_implementations retain_runner_selection \
        "$provider_targets_example" selected_targets selected_gpus || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: Docker Compose could not inspect every selected runner target. No disposable service was started.'
    visit_runner_backed_implementations verify_provider_proof_runner_inputs \
        selected_targets "$revision"
    local -a runner_services=()
    visit_runner_backed_implementations append_implementation_runner_service \
        runner_services

    local provider_input_id
    status=0
    provider_input_id="$(
        "$image_build_inputs" id provider "$revision" "$image_platform" "$provider_product_selection"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: committed provider inputs could not be identified. No disposable service was started.'
    local provider_ref provider_image_id
    provider_ref="$("$local_image_reference" provider "$provider_input_id")"
    status=0
    provider_image_id="$(
        "$image_identity_resolver" provider "$provider_ref" "$provider_input_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: the required provider image is not ready locally. No disposable service was started.' \
        "Build it with: make provider/image/build PRODUCT=$provider_product_selection"
    local provider_contract_inventory
    provider_contract_inventory="$(render_provider_contract_inventory)"
    require_provider_contract_inventory \
        "$provider_image_id" "$provider_contract_inventory"
    status=0
    visit_runner_backed_implementations resolve_implementation_runner_image \
        selected_targets "$revision" "$image_platform" runner_images || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: one or more required runner images are not ready locally. No disposable service was started.' \
        'Build the missing image with: make runner/image/build RUNNER=<runner> TARGET=<target>'

    local -r fixture_ref=magnet-deploy/python-unit-test:local
    local fixture_image_id
    status=0
    fixture_image_id="$(
        run_bounded 60s docker image inspect --format '{{.Id}}' "$fixture_ref"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin provider proof: the reviewed fixture image $fixture_ref is unavailable. No disposable service was started." \
        'Prepare it with: make check/test-image'
    [[ "$fixture_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        'Cannot begin provider proof: Docker returned a malformed fixture image identity. No disposable service was started.'

    local project check_lock proof_selection key
    proof_selection="$(
        for key in "${product_implementation_refs[@]}"; do
            [[ -z "${product_runner_ref_by_implementation[$key]}" ]] ||
                printf '%s=%s\n' "$key" "${selected_targets[$key]}"
        done
    )"
    derive_disposable_proof_scope \
        project check_lock provider "$provider_product_id" "$proof_selection"
    acquire_runtime_lock "$check_lock" \
        "provider proof for product $provider_product_id"

    local fixture_directory='' composition_snapshot='' normal_composition_snapshot=''
    local cleanup_composition_snapshot=''
    local fixture_init_container="$project-fixture-init"
    local fixture_init_effect_possible=0 project_effect_possible=0
    local scenario_start_attempted=0

    run_provider_check_compose() {
        local deadline=$1
        shift
        run_bounded "$deadline" docker compose -p "$project" \
            --project-directory "$repo_root" -f "$composition_snapshot" "$@"
    }

    require_owned_proof_containers() {
        local rendered expected records row container service owner checkout deployment oneoff extra image entry expected_image
        local -A observed_services=()
        rendered="$(run_provider_check_compose 60s config --format json)" || return
        expected="$(printf '%s' "$rendered" | python3 -B -P -c '
import json, re, sys
try:
    for name, service in json.load(sys.stdin)["services"].items():
        image = service["image"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", name) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError()
        print(name + "\t" + image)
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
')" || return
        records="$(run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --format '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}')" || return
        while IFS= read -r row; do
            [[ -n "$row" ]] || continue
            IFS=$'\t' read -r container service owner checkout deployment oneoff extra <<< "$row"
            [[ "$container" =~ ^[0-9a-f]{64}$ && "$service" =~ ^[a-z0-9][a-z0-9_.-]*$ && "$owner" == "$project" && \
                "$checkout" == "$repo_root" && "$deployment" == "$project" && \
                "$oneoff" == False && -z "${extra:-}" ]] || return 1
            [[ -z "${observed_services[$service]+present}" ]] || return 1
            observed_services[$service]=1
            expected_image=''
            while IFS=$'\t' read -r entry image; do
                [[ "$entry" != "$service" ]] || expected_image=$image
            done <<< "$expected"
            [[ -n "$expected_image" ]] || return 1
            image="$(run_bounded 60s docker inspect --format '{{.Image}}' "$container")" || return
            [[ "$image" == "$expected_image" ]] || return 1
        done <<< "$records"
    }


    finish_provider_check() {
        local primary_status=$? cleanup_status=0 evidence_status=0
        trap - EXIT
        set +e
        if (( primary_status == 130 || primary_status == 143 )); then
            if (( ! fixture_init_effect_possible && ! project_effect_possible )) && \
                [[ -n "$fixture_directory" && \
                ( -e "$fixture_directory" || -L "$fixture_directory" ) ]]; then
                rm -rf -- "$fixture_directory" || true
            fi
            printf '%s\n' \
                "Provider proof cancellation returned immediately; init container $fixture_init_container, project $project, or private fixture $fixture_directory may remain." \
                'Inspect the project and printed fixture path before retrying; retained containers may require their original frozen plan for reconciliation.' >&2 || true
            exit "$primary_status"
        fi

        if (( fixture_init_effect_possible )); then
            cleanup_status=0
            reconcile_owned_provider_fixture_init_container \
                "$project" "$fixture_init_container" || cleanup_status=$?
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                exit_external_failure "$cleanup_status" \
                    "Provider fixture-init cleanup was interrupted; container $fixture_init_container and directory $fixture_directory may remain."
            elif (( cleanup_status == 0 )); then
                fixture_init_effect_possible=0
            else
                printf 'Warning: could not remove provider fixture-init container %s; preserving private fixture %s.\n' \
                    "$fixture_init_container" "$fixture_directory" >&2 || true
                (( primary_status != 0 )) || primary_status=$cleanup_status
            fi
        fi

        if (( project_effect_possible )); then
            [[ -z "$cleanup_composition_snapshot" ]] || composition_snapshot=$cleanup_composition_snapshot
            if ! ( require_owned_proof_containers ); then
                printf 'Warning: provider proof project %s has unconfirmed container ownership; preserving it and fixture %s.\n' \
                    "$project" "$fixture_directory" >&2 || true
                (( primary_status != 0 )) || primary_status=1
            else
            if (( primary_status != 0 && scenario_start_attempted )); then
                run_provider_check_compose 60s kill >/dev/null 2>&1 || \
                    evidence_status=$?
                if (( evidence_status == 130 || evidence_status == 143 )); then
                    exit_external_failure "$evidence_status" \
                        "Provider proof participant termination was interrupted; project $project and fixture $fixture_directory may remain."
                fi
                if (( evidence_status == 0 )); then
                    evidence_status=0
                    run_provider_check_compose 60s ps -a >&2 || \
                        evidence_status=$?
                    if (( evidence_status == 130 || evidence_status == 143 )); then
                        exit_external_failure "$evidence_status" \
                            "Provider proof evidence collection was interrupted; project $project and fixture $fixture_directory may remain."
                    elif (( evidence_status != 0 )); then
                        printf 'Warning: Docker Compose could not report provider proof service state for project %s.\n' \
                            "$project" >&2 || true
                    fi
                    evidence_status=0
                    # A failed disclosure assertion must not publish the raw
                    # evidence it just detected. G01 and ProArt proofs keep logs
                    # private and retain service-state/cleanup diagnostics;
                    # default-product bounded log diagnostics are unchanged.
                    if [[ "$provider_product_selection" == default ]]; then
                        run_provider_check_compose 60s logs --no-color --tail 80 \
                            fixture provider "${runner_services[@]}" >&2 || \
                            evidence_status=$?
                    fi
                    if (( evidence_status == 130 || evidence_status == 143 )); then
                        exit_external_failure "$evidence_status" \
                            "Provider proof evidence collection was interrupted; project $project and fixture $fixture_directory may remain."
                    elif (( evidence_status != 0 )); then
                        printf 'Warning: Docker Compose could not report bounded provider proof logs for project %s.\n' \
                            "$project" >&2 || true
                    fi
                    # Shared delivery emits the core-owned bounded diagnostic
                    # projection, without scientific bodies or private causes.
                    evidence_status=0
                    run_provider_check_compose 60s logs --no-color --tail 80 delivery >&2 || evidence_status=$?
                    if (( evidence_status == 130 || evidence_status == 143 )); then
                        exit_external_failure "$evidence_status" \
                            'Delivery diagnostic collection was interrupted; the disposable proof may remain.'
                    elif (( evidence_status != 0 )); then
                        printf '%s\n' 'Warning: bounded delivery diagnostics could not be collected.' >&2 || true
                    fi
                else
                    printf 'Warning: could not stop provider proof project %s; skipped mutable failure logs.\n' \
                        "$project" >&2 || true
                fi
            fi

            cleanup_status=0
            ( require_frozen_volume_ownership "$project" "$project" "$composition_snapshot" \
                'The disposable proof may remain.' ) || cleanup_status=$?
            if (( cleanup_status == 0 )); then
                run_provider_check_compose 2m \
                    down --timeout 0 --volumes --remove-orphans || cleanup_status=$?
            fi
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                exit_external_failure "$cleanup_status" \
                    "Provider proof cleanup was interrupted; project $project and fixture $fixture_directory may remain."
            elif (( cleanup_status == 0 )); then
                project_effect_possible=0
            else
                printf 'Warning: could not remove provider proof project %s; preserving private fixture %s.\n' \
                    "$project" "$fixture_directory" >&2 || true
                (( primary_status != 0 )) || primary_status=$cleanup_status
            fi
            fi
        fi

        if (( ! fixture_init_effect_possible && ! project_effect_possible )) && \
            [[ -n "$fixture_directory" && \
            ( -e "$fixture_directory" || -L "$fixture_directory" ) ]]; then
            cleanup_status=0
            rm -rf -- "$fixture_directory" || cleanup_status=$?
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                exit_external_failure "$cleanup_status" \
                    "Provider proof fixture cleanup was interrupted; directory $fixture_directory may remain."
            elif (( cleanup_status != 0 )); then
                printf 'Warning: could not remove provider proof fixture directory: %s\n' \
                    "$fixture_directory" >&2 || true
                (( primary_status != 0 )) || primary_status=$cleanup_status
            fi
        fi
        if (( primary_status == 0 )); then
            printf 'Provider composition proved: scenario=%s provider=%s runners=%s fixture=%s\n' \
                "$scenario" "$provider_image_id" "${#runner_images[@]}" \
                "$fixture_image_id" || primary_status=$?
        fi
        exit "$primary_status"
    }

    trap finish_provider_check EXIT
    umask 077
    fixture_directory="$(mktemp -d)" || fail \
        'Cannot begin provider proof: a private fixture directory could not be created. No disposable service was started.'

    # One engine probe supplies both private-fixture and provider host identities.
    local fixture_helper_uid fixture_helper_gid
    local -a fixture_identity_map=()
    local provider_host_uid provider_host_gid
    local secret_access="$repo_root/scripts/provider-secret-access.sh"
    require_source_file "$secret_access"
    source "$secret_access"
    selected_engine_identity_map fixture_identity_map "$fixture_image_id" 'provider proof' \
        "$operator_uid" "$operator_gid" "$provider_secret_uid" "$provider_secret_uid" || return
    fixture_helper_uid=${fixture_identity_map[0]} fixture_helper_gid=${fixture_identity_map[1]}
    provider_host_uid=${fixture_identity_map[2]} provider_host_gid=${fixture_identity_map[3]}
    for id in "$fixture_helper_uid" "$fixture_helper_gid" "$provider_host_uid" "$provider_host_gid"; do
        [[ "$id" =~ ^(0|[1-9][0-9]*)$ ]] || fail \
            'Cannot begin provider proof: the shared identity probe returned an invalid ID. No disposable service was started.'
    done
    local provider_fixture_directory_acl="user::rwx,user:$provider_host_uid:r-x,group::---,mask::r-x,other::---"
    local provider_fixture_file_acl="user::rw-,user:$provider_host_uid:r--,group::---,mask::r--,other::---"
    status=0
    reconcile_owned_provider_fixture_init_container \
        "$project" "$fixture_init_container" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: prior fixture initialization state could not be reconciled. No new disposable service was started.'

    fixture_init_effect_possible=1
    status=0
    run_bounded 60s docker run --name "$fixture_init_container" \
        --label "io.magnet.checkout=$repo_root" \
        --label "io.magnet.proof-project=$project" \
        --label "io.magnet.operation=$provider_fixture_init_operation" \
        --network none --cap-drop ALL --security-opt no-new-privileges:true \
        --user "$fixture_helper_uid:$fixture_helper_gid" \
        --volume "$fixture_directory:/out" \
        --entrypoint python "$fixture_image_id" \
        -P "$proof_fixture" init /out || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: the reviewed fixture-init container did not initialize private peer material.'
    status=0
    reconcile_owned_provider_fixture_init_container \
        "$project" "$fixture_init_container" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: fixture material was initialized, but the exact init container could not be reconciled.'
    fixture_init_effect_possible=0
    for path in "$fixture_directory/provider" "$fixture_directory/peer"; do
        [[ -d "$path" && ! -L "$path" && \
           "$(stat -Lc '%u:%g' -- "$path")" == "$operator_uid:$operator_gid" ]] || fail \
            "Cannot begin provider proof: the container-created fixture $path is not owned by the host operator. The selected user mapping was not verified."
    done

    local provider_fixture="$fixture_directory/provider"
    local peer_fixture="$fixture_directory/peer"
    local implementation_fixture="$provider_fixture/implementations"
    local secret_fixture="$provider_fixture/secrets"
    command -v setfacl >/dev/null || fail \
        'Cannot begin provider proof: host command setfacl is required to grant the fixed provider UID access to ephemeral fixture material.'
    local -a fixture_directories=(
        "$provider_fixture" "$implementation_fixture"
        "$secret_fixture" "$peer_fixture"
    )
    local -a fixture_files=(
        "$provider_fixture/provider.toml"
        "$provider_fixture/provider.signing.private.json"
        "$provider_fixture/server-a-ca.crt"
        "$peer_fixture/server.crt"
        "$peer_fixture/server.key"
    )
    for key in "${product_implementation_refs[@]}"; do
        fixture_files+=("$implementation_fixture/$key.toml")
    done
    [[ -z "$(find "$secret_fixture" -mindepth 1 \
        ! -type d ! -type f -print -quit)" ]] || fail \
        'Cannot begin provider proof: the product fixture created an unsupported secret entry.'
    local -a product_secret_directories=() product_secret_files=()
    mapfile -d '' -t product_secret_directories < <(
        find "$secret_fixture" -mindepth 1 -type d -print0
    )
    mapfile -d '' -t product_secret_files < <(
        find "$secret_fixture" -mindepth 1 -type f -print0
    )
    fixture_directories+=("${product_secret_directories[@]}")
    fixture_files+=("${product_secret_files[@]}")
    local -r interpreter_outage_container_path=/fixture/interpreter.unavailable
    local interpreter_outage_marker=''
    local replacement_hold=''
    local next_job_hold=''
    local start_replay_hold=''
    if [[ "$scenario" == interpreter-outage ]]; then
        interpreter_outage_marker="$peer_fixture/${interpreter_outage_container_path##*/}"
        install -m 0600 /dev/null "$interpreter_outage_marker" || fail \
            'Cannot begin provider outage proof: the interpreter outage marker could not be created.'
        [[ -f "$interpreter_outage_marker" && \
            ! -L "$interpreter_outage_marker" ]] || fail \
            'Cannot begin provider outage proof: the interpreter outage marker is not a regular file.'
        fixture_files+=("$interpreter_outage_marker")
    fi
    if [[ "$scenario" == g01-recovery ]]; then
        replacement_hold="$peer_fixture/replacement.hold"
        install -m 0600 /dev/null "$replacement_hold" || fail \
            'Cannot begin G01 recovery proof: the host-owned replacement hold could not be created. No service was started.'
        fixture_files+=("$replacement_hold")
    fi
    if [[ "$scenario" == g01-start-replay ]]; then
        start_replay_hold="$peer_fixture/start-replay.hold"
        next_job_hold="$peer_fixture/next-job.hold"
        local start_marker
        for start_marker in "$start_replay_hold" "$next_job_hold"; do
            install -m 0600 /dev/null "$start_marker" || fail \
                'Cannot begin G01 start replay proof: a host-owned start or next-Job hold could not be created. No service was started.'
            fixture_files+=("$start_marker")
        done
    fi
    setfacl --remove-default -- "$fixture_directory" || fail \
        'Cannot begin provider proof: default ACLs could not be removed from the private fixture.'
    setfacl --remove-all -- "$fixture_directory" \
        "${fixture_directories[@]}" "${fixture_files[@]}" || fail \
        'Cannot begin provider proof: inherited ACLs could not be removed from the private fixture.'
    setfacl -m "u::rwx,u:$provider_host_uid:--x,g::---,m::--x,o::---" \
        "$fixture_directory" || fail \
        'Cannot begin provider proof: provider traversal access could not be granted to the private fixture.'
    setfacl -m "$provider_fixture_directory_acl" \
        "${fixture_directories[@]}" || fail \
        'Cannot begin provider proof: provider directory access could not be granted to the private fixture.'
    setfacl -m "$provider_fixture_file_acl" "${fixture_files[@]}" || fail \
        'Cannot begin provider proof: provider file access could not be granted to the private fixture.'

    export IMAGE_PLATFORM="$image_platform"
    export PROVIDER_IMAGE_REF="$provider_image_id"
    export PROVIDER_CHECK_FIXTURE_IMAGE_REF="$fixture_image_id"
    export PROVIDER_CONFIG_PATH="$provider_fixture/provider.toml"
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$provider_fixture/provider.signing.private.json"
    export PROVIDER_CHECK_SERVER_A_CA_CERTIFICATE="$provider_fixture/server-a-ca.crt"
    export PROVIDER_CHECK_PEER_DIRECTORY="$peer_fixture"
    export PROVIDER_CHECK_INTERPRETER_UNAVAILABILITY_MARKER="$interpreter_outage_container_path"
    export PROVIDER_DEPLOYMENT="$project"
    export PROVIDER_STOP_GRACE_SECONDS="$provider_stop_grace_seconds"
    export PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS="$provider_maximum_shutdown_drain_seconds"
    export PROVIDER_STARTUP_WAIT_SECONDS="$provider_startup_wait_seconds"
    composition_snapshot="$fixture_directory/compose.yml"
    local runner_restart_override="$fixture_directory/runner-restart.yml"
    freeze_provider_proof_restart_override \
        "$runner_restart_override" runner_services || fail \
        'Cannot begin provider proof: runner restart policy could not be frozen in the private fixture.'
    local -a compose_files=()
    visit_runner_backed_implementations append_frozen_implementation_runner \
        selected_targets selected_gpus runner_images compose_files
    compose_files+=(-f "$provider_compose")
    visit_provider_implementations append_provider_proof_binding \
        "$provider_fixture" compose_files
    compose_files+=(
        -f "$provider_deployment_compose"
        -f "$provider_check_compose"
        -f "$product_check_compose"
        -f "$runner_restart_override"
    )
    if [[ "$scenario" == g01-recovery ]]; then
        # Both frozen topologies use the same peer campaign and image/volumes.
        # Only the first boot opts into a projection fault; replacement serves normally.
        local recovery_peer_override="$fixture_directory/recovery-peer.yml"
        freeze_compose_snapshot "$recovery_peer_override" \
            $'services:\n  fixture:\n    command: [serve-recovery, /fixture]' || fail \
            'Cannot begin G01 recovery proof: the private peer command could not be frozen. No service was started.'
        compose_files+=(-f "$recovery_peer_override")
    fi
    if [[ "$scenario" == g01-start-replay ]]; then
        local start_peer_override="$fixture_directory/start-peer.yml"
        freeze_compose_snapshot "$start_peer_override" \
            $'services:\n  fixture:\n    command: [serve-start-replay, /fixture]' || fail \
            'Cannot begin G01 start replay proof: the private peer command could not be frozen. No service was started.'
        compose_files+=(-f "$start_peer_override")
    fi
    local rendered_composition
    status=0
    rendered_composition="$(
        render_provider_proof_compose "$scenario" "$project" "${compose_files[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: Docker Compose could not render the disposable topology. No provider or runner service was started.'
    [[ -n "$rendered_composition" ]] || fail \
        'Cannot begin provider proof: Docker Compose returned an empty disposable topology. No provider or runner service was started.'
    status=0
    freeze_compose_snapshot "$composition_snapshot" "$rendered_composition" || \
        status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider proof: the private Compose snapshot could not be frozen as one nonempty read-only regular file.' \
        'No provider or runner service was started.'
    cleanup_composition_snapshot=$composition_snapshot

    # Bootstrap only the real fixture on the existing Compose-owned internal
    # network. Keep this snapshot available to the EXIT trap until the final
    # route-bearing plan is frozen.
    local bootstrap_revision
    capture_clean_checkout_revision bootstrap_revision provider-proof
    [[ "$bootstrap_revision" == "$revision" ]] || fail \
        'Cannot begin provider proof: checkout changed before fixture bootstrap.'
    require_owned_proof_containers || fail \
        'Cannot begin provider proof: the disposable project contains a container without matching ownership and image receipts. No service was changed.'
    require_frozen_volume_ownership "$project" "$project" "$composition_snapshot" \
        'No disposable service was started.'
    project_effect_possible=1
    run_provider_check_compose 2m down --timeout 0 --volumes --remove-orphans
    scenario_start_attempted=1
    run_provider_check_compose 3m up -d --wait --wait-timeout "$provider_startup_wait_seconds" \
        --no-deps --no-build --pull never fixture
    local bootstrap_fixture bootstrap_network_name bootstrap_network_record
    local bootstrap_network bootstrap_internal bootstrap_owner bootstrap_key bootstrap_extra bootstrap_ip
    bootstrap_fixture="$(run_provider_check_compose 60s ps -q --no-trunc --all fixture)" || return
    [[ "$bootstrap_fixture" =~ ^[0-9a-f]{64}$ ]] || fail \
        'Cannot continue provider proof: the bootstrapped fixture identity is unconfirmed.'
    bootstrap_network_name="$(run_provider_check_compose 60s config --format json | python3 -B -P -c \
        'import json,sys; print(json.load(sys.stdin)["networks"]["default"]["name"])')" || return
    bootstrap_network_record="$(run_bounded 60s docker network inspect \
        --format $'{{.Id}}\t{{.Internal}}\t{{index .Labels "com.docker.compose.project"}}\t{{index .Labels "com.docker.compose.network"}}' \
        "$bootstrap_network_name")" || fail \
        'Cannot continue provider proof: the fixture network could not be inspected.'
    IFS=$'\t' read -r bootstrap_network bootstrap_internal bootstrap_owner bootstrap_key bootstrap_extra <<< "$bootstrap_network_record"
    [[ "$bootstrap_network_record" != *$'\n'* && "$bootstrap_network" =~ ^[0-9a-f]{64}$ && \
       "$bootstrap_internal" == true && "$bootstrap_owner" == "$project" && "$bootstrap_key" == default && \
       -z "${bootstrap_extra:-}" ]] || fail \
        'Cannot continue provider proof: the exact fixture network lacks its internal project receipt.'
    bootstrap_ip="$(run_bounded 60s docker inspect \
        --format "{{range .NetworkSettings.Networks}}{{if eq .NetworkID \"$bootstrap_network\"}}{{.IPAddress}}{{end}}{{end}}" \
        "$bootstrap_fixture")" || fail \
        'Cannot continue provider proof: the fixture network address could not be observed.'
    [[ "$bootstrap_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail \
        'Cannot continue provider proof: the fixture has no single IPv4 address on its internal network.'

    # The same disposable init receipt owns this offline helper and its two
    # exclusive outputs; neither credentials nor SDK source are copied.
    fixture_init_effect_possible=1
    status=0
    run_bounded 60s docker run --name "$fixture_init_container" \
        --label "io.magnet.checkout=$repo_root" --label "io.magnet.proof-project=$project" \
        --label "io.magnet.operation=$provider_fixture_init_operation" --network none \
        --cap-drop ALL --security-opt no-new-privileges:true \
        --user "$fixture_helper_uid:$fixture_helper_gid" --volume "$fixture_directory:/out" \
        --entrypoint python "$fixture_image_id" -I -B /test-suites/integration/provider_route_fixture.py \
        --policy /out/provider/provider.toml --policy-output /out/provider/provider.route.toml \
        --compose-output /out/route.compose.json --network-id "$bootstrap_network" \
        --fixture-ip "$bootstrap_ip" --image "$provider_image_id" --project "$project" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider proof: the selected fixture route could not be rendered.'
    reconcile_owned_provider_fixture_init_container "$project" "$fixture_init_container"
    fixture_init_effect_possible=0
    setfacl -m "$provider_fixture_file_acl" "$provider_fixture/provider.route.toml" || fail \
        'Cannot continue provider proof: the provider cannot read its frozen route policy.'
    export PROVIDER_CONFIG_PATH="$provider_fixture/provider.route.toml"
    compose_files+=(-f "$fixture_directory/route.compose.json")
    rendered_composition="$(render_provider_proof_compose "$scenario" "$project" "${compose_files[@]}")" || fail \
        'Cannot continue provider proof: the SDK route topology could not be rendered.'
    local route_snapshot="$fixture_directory/compose-route.yml"
    freeze_compose_snapshot "$route_snapshot" "$rendered_composition" || fail \
        'Cannot continue provider proof: the SDK route topology could not be frozen.'
    composition_snapshot=$route_snapshot
    local current_fixture current_ip
    current_fixture="$(run_provider_check_compose 60s ps -q --no-trunc --all fixture)" || return
    current_ip="$(run_bounded 60s docker inspect \
        --format "{{range .NetworkSettings.Networks}}{{if eq .NetworkID \"$bootstrap_network\"}}{{.IPAddress}}{{end}}{{end}}" \
        "$bootstrap_fixture")" || return
    [[ "$current_fixture" == "$bootstrap_fixture" && "$current_ip" == "$bootstrap_ip" ]] || fail \
        'Cannot continue provider proof: the fixture identity or observed address changed after route rendering.'

    if [[ "$scenario" == g01-recovery ]]; then
        normal_composition_snapshot=$composition_snapshot
        composition_snapshot="$fixture_directory/compose-fault.yml"
        local fault_override="$fixture_directory/projection-fault.yml"
        freeze_compose_snapshot "$fault_override" \
            $'services:\n  runner-g01:\n    command: [/opt/g01/runner/serve.sh, --projection-failure-check]' || fail \
            'Cannot begin G01 recovery proof: the diagnostic runner command could not be frozen. No provider or runner was started.'
        status=0
        rendered_composition="$(
            run_bounded 60s docker compose -p "$project" \
                --project-directory "$repo_root" \
                -f "$normal_composition_snapshot" -f "$fault_override" config
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot begin G01 recovery proof: Docker Compose could not render the fault topology. No provider or runner was started.'
        freeze_compose_snapshot "$composition_snapshot" "$rendered_composition" || fail \
            'Cannot begin G01 recovery proof: the fault topology could not be frozen. No provider or runner was started.'
    fi

    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision provider-proof
    [[ "$confirmed_revision" == "$revision" ]] || fail \
        'Cannot begin provider proof: the checkout revision changed after the disposable topology was rendered. No provider or runner service was started.'

    # Start and verify the generated proxy only after the fixture identity is
    # stable; its dependency runs the SDK initializer for the private volume.
    local proof_proxy proof_initializer proof_initializer_id proof_initializer_receipt
    proof_proxy="$(api_route_service "$project" "$composition_snapshot" "$project" "$provider_image_id" proxy)" || fail \
        'Cannot continue provider proof: the frozen SDK proxy role is invalid.'
    proof_initializer="$(api_route_service "$project" "$composition_snapshot" "$project" "$provider_image_id" initializer)" || fail \
        'Cannot continue provider proof: the frozen SDK initializer role is invalid.'
    require_frozen_volume_ownership "$project" "$project" "$composition_snapshot" \
        'The disposable fixture is running; no provider was started.'
    cleanup_composition_snapshot=$composition_snapshot
    run_provider_check_compose 3m up -d --wait --wait-timeout "$provider_startup_wait_seconds" \
        --no-recreate --no-build --pull never "$proof_proxy"
    require_running_service_image "$project" "$composition_snapshot" "$proof_proxy" "$provider_image_id" \
        'The disposable proof route may remain.' "$project"
    proof_initializer_id="$(run_provider_check_compose 60s ps -q --no-trunc --all "$proof_initializer")" || return
    [[ "$proof_initializer_id" =~ ^[0-9a-f]{64}$ ]] || fail \
        'Cannot continue provider proof: the SDK route initializer identity is unconfirmed.'
    proof_initializer_receipt="$(run_bounded 60s docker inspect \
        --format $'{{.Image}}\t{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' \
        "$proof_initializer_id")" || return
    [[ "$proof_initializer_receipt" == "$provider_image_id"$'\t'exited$'\t'0$'\t'false ]] || fail \
        'Cannot continue provider proof: the exact SDK route initializer did not complete cleanly.'
    current_fixture="$(run_provider_check_compose 60s ps -q --no-trunc --all fixture)" || return
    current_ip="$(run_bounded 60s docker inspect \
        --format "{{range .NetworkSettings.Networks}}{{if eq .NetworkID \"$bootstrap_network\"}}{{.IPAddress}}{{end}}{{end}}" \
        "$bootstrap_fixture")" || return
    [[ "$current_fixture" == "$bootstrap_fixture" && "$current_ip" == "$bootstrap_ip" ]] || fail \
        'Cannot continue provider proof: the fixture changed while its SDK route started.'
    # Keep the observed fixture alive while starting the remaining services.
    run_provider_check_compose 3m up -d --no-recreate --no-build --pull never


    local fixture_container delivery_container provider_container service container
    local -a runner_containers=()
    fixture_container="$(
        run_provider_check_compose 60s ps -q --no-trunc --all fixture
    )"
    delivery_container="$(
        run_provider_check_compose 60s ps -q --no-trunc --all delivery
    )"
    provider_container="$(
        run_provider_check_compose 60s ps -q --no-trunc --all provider
    )"
    for service in "${runner_services[@]}"; do
        container="$(
            run_provider_check_compose 60s ps -q --no-trunc --all "$service"
        )"
        runner_containers+=("$container")
    done
    local observed
    for observed in \
        "$fixture_container" "$delivery_container" "$provider_container" "${runner_containers[@]}"; do
        [[ "$observed" =~ ^[0-9a-f]{64}$ ]] || fail \
            'Cannot complete provider proof: the disposable project did not identify exactly one container per service.'
    done

    local observed_images expected_images
    local -A runner_roles_by_service=()
    local -a expected_image_records=("$fixture_image_id" "$fixture_image_id" "$provider_image_id")
    for key in "${product_implementation_refs[@]}"; do
        [[ -n "${product_runner_ref_by_implementation[$key]}" ]] || continue
        expected_image_records+=("${runner_images[$key]}")
        implementation_runner_service service "$key"
        runner_roles_by_service[$service]=${product_runner_ref_by_implementation[$key]}
    done
    printf -v expected_images '%s\n' "${expected_image_records[@]}"
    expected_images=${expected_images%$'\n'}
    status=0
    observed_images="$(
        run_bounded 60s docker inspect --format '{{.Image}}' \
            "$fixture_container" "$delivery_container" "$provider_container" \
            "${runner_containers[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider proof: Docker could not inspect the exact scenario images.'
    [[ "$observed_images" == "$expected_images" ]] || fail \
        'Cannot complete provider proof: one or more scenario containers did not use the selected immutable image.'

    if [[ "$scenario" == interpreter-outage ]]; then
        local observed_status='' participant_states last_observation=unavailable
        local status_observed=0
        local observation_deadline=$((
            SECONDS + interpreter_outage_observation_seconds
        ))
        while (( SECONDS < observation_deadline )); do
            status=0
            observed_status="$(
                run_bounded 5s docker exec "$provider_container" \
                    magnet-provider-product status \
                    2>/dev/null
            )" || status=$?
            if (( status == 130 || status == 143 )); then
                exit "$status"
            elif (( status == 0 )); then
                status_observed=1
                last_observation=$observed_status
            else
                status_observed=0
                last_observation="status command failed with $status"
            fi

            status=0
            participant_states="$(
                run_bounded 5s docker inspect --format '{{.State.Running}}' \
                    "$fixture_container" "$delivery_container" "$provider_container" \
                    "${runner_containers[@]}"
            )" || status=$?
            if (( status == 130 || status == 143 )); then
                exit "$status"
            fi
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot complete provider outage proof: Docker could not inspect the exact scenario participants while waiting for degradation.'
            local expected_running_states
            printf -v expected_running_states 'true\n%.0s' \
                "${expected_image_records[@]}"
            expected_running_states=${expected_running_states%$'\n'}
            [[ "$participant_states" == "$expected_running_states" ]] || fail \
                'Cannot complete provider outage proof: a scenario participant stopped before live interpreter degradation was proved.' \
                "Running states (fixture, delivery, provider, runners): ${participant_states//$'\n'/, }"
            if (( status_observed )) && \
                [[ "$observed_status" == unready:analysis ]]; then
                break
            fi
            sleep 1
        done
        if (( ! status_observed )) || \
            [[ "$observed_status" != unready:analysis ]]; then
            fail \
                "Cannot complete provider outage proof: no status poll begun during the $interpreter_outage_observation_seconds-second observation window observed unready:analysis." \
                "Last status observation: $last_observation"
        fi
        status=0
        rm -- "$interpreter_outage_marker" || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue provider outage proof: the interpreter outage marker could not be removed, so recovery cannot be proved and cleanup will attempt to stop the disposable scenario.'
    fi

    local fixture_status provider_status runner_status index
    local terminal_fingerprint=''
    if [[ "$scenario" == g01-start-replay ]]; then
        local start_peer_logs start_runner_logs start_gate_observed=0
        local start_deadline=$((SECONDS + 120))
        while (( SECONDS < start_deadline )); do
            status=0
            start_peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release G01 start replay: bounded peer logs could not be inspected for the committed start and waiting replay.'
            if [[ "$start_peer_logs" == *event=start_committed_without_receipt* && \
                "$start_peer_logs" == *event=start_replay_waiting* ]]; then
                start_gate_observed=1
                break
            fi
            sleep 1
        done
        (( start_gate_observed )) || fail \
            'Cannot release G01 start replay: the peer did not observe the committed start and sole waiting replay. The peer response wait is limited to 20 seconds; no second 503 retry is allowed.'
        status=0
        start_runner_logs="$(run_bounded 5s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release G01 start replay: bounded runner logs could not be inspected before computation.'
        verify_g01_prediction_count 0 "$start_runner_logs"
        status=0
        rm -- "$start_replay_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 start replay: its host-owned response hold could not be removed; the next Job remains held.'

        start_deadline=$((SECONDS + 120))
        local start_provider_logs first_start_job_skipped=0
        while (( SECONDS < start_deadline )); do
            status=0
            start_peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release the next G01 Job: bounded peer logs could not be inspected for the replay receipt.'
            status=0
            start_provider_logs="$(run_bounded 5s docker logs --tail 80 "$provider_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release the next G01 Job: bounded provider logs could not be inspected for the skipped active replay.'
            if [[ "$start_peer_logs" == *event=start_replay_receipt_sent* && \
                "$start_provider_logs" == *attempt_active_replay_skipped* ]]; then
                first_start_job_skipped=1
                break
            fi
            sleep 1
        done
        (( first_start_job_skipped )) || fail \
            'Cannot release the next G01 Job: the replay receipt and provider skip event were not observed within two minutes.'
        status=0
        start_runner_logs="$(run_bounded 30s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release the next G01 Job: bounded runner logs could not verify that the ambiguous Attempt ran no prediction.'
        verify_g01_prediction_count 0 "$start_runner_logs"
        status=0
        rm -- "$next_job_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 start replay: the ambiguous Attempt was skipped, but the next-Job hold could not be removed.'
    fi
    if [[ "$scenario" == g01-recovery ]]; then
        local first_runner=${runner_containers[0]} peer_logs replacement_image_state
        wait_runner_provider_retirement "$first_runner" "$provider_container" \
            "${runner_roles_by_service[${runner_services[0]}]}" fault 300

        local receipt_deadline=$((SECONDS + 120)) receipt_observed=0
        while (( SECONDS < receipt_deadline )); do
            status=0
            peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot complete G01 recovery proof: bounded peer logs could not be collected while waiting for the failure receipt.'
            if [[ "$peer_logs" == *event=failure_receipt_sent* ]]; then
                receipt_observed=1
                break
            fi
            sleep 1
        done
        (( receipt_observed )) || fail \
            'Cannot continue G01 recovery proof: the private peer did not confirm sending the fixed failure receipt within two minutes; the second Job remains held.'

        composition_snapshot=$normal_composition_snapshot
        run_provider_check_compose 3m up -d --no-build --pull never \
            --no-deps --force-recreate runner-g01
        container="$(run_provider_check_compose 60s ps -q --no-trunc --all runner-g01)"
        [[ "$container" =~ ^[0-9a-f]{64}$ && "$container" != "$first_runner" ]] || fail \
            'Cannot continue G01 recovery proof: Docker did not identify a distinct replacement runner container; the second Job remains held.'
        status=0
        replacement_image_state="$(
            run_bounded 30s docker inspect --format '{{.Image}} {{.State.Running}} {{json .Config.Cmd}}' "$container"
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 recovery proof: the replacement image and running state could not be inspected; the second Job remains held.'
        [[ "$replacement_image_state" == "${runner_images[g01]} true [\"/opt/g01/runner/serve.sh\"]" ]] || fail \
            'Cannot continue G01 recovery proof: the replacement is not running the selected immutable image with the normal serving command; the second Job remains held.'
        runner_containers[0]=$container
        status=0
        rm -- "$replacement_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 recovery proof: the replacement is running, but its Job hold could not be removed; cleanup will stop the disposable project.'
        printf 'G01 recovery replaced failed runner %s with %s using the same immutable image.\n' \
            "$first_runner" "$container"
    fi
    if [[ "$provider_product_selection" == proart && "$scenario" == nominal ]]; then
        local peer_logs peer_running peer_drained=0 peer_deadline=$((SECONDS + 600))
        while (( SECONDS < peer_deadline )); do
            status=0
            peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot complete provider proof: the ProArt fixture readiness could not be observed.'
            status=0
            peer_running="$(run_bounded 5s docker inspect --format '{{.State.Running}}' "$fixture_container")" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot complete provider proof: the ProArt fixture running state could not be observed.'
            [[ "$peer_running" == true ]] || fail \
                'Cannot complete provider proof: the ProArt fixture stopped before the provider drained.'
            if [[ $'\n'"$peer_logs"$'\n' == *$'\n'event=proart_jobs_drained$'\n'* ]]; then
                peer_drained=1
                break
            fi
            sleep 1
        done
        (( peer_drained )) || fail \
            'Cannot complete provider proof: the ProArt fixture did not observe all three completed Jobs and drained feeds within 10 minutes.'
    else
        status=0
        fixture_status="$(run_bounded 10m docker wait "$fixture_container")" || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete provider proof: the fixture terminal status was not observed within 10 minutes.'
        [[ "$fixture_status" == 0 ]] || fail \
            "Cannot complete provider proof: the fixture rejected or did not observe the completed Job (exit $fixture_status)."
    fi

    if [[ "$scenario" == g01-recovery ]]; then
        local participant_logs
        for container in "$provider_container" "${runner_containers[@]}"; do
            status=0
            participant_logs="$(run_bounded 30s docker logs --tail 80 "$container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot complete G01 recovery proof: bounded participant logs could not be inspected for private fault disclosure.'
            [[ "$participant_logs" != *private-g01-projection-fault* ]] || fail \
                'Cannot complete G01 recovery proof: a participant log disclosed the private fault sentinel.'
        done
    fi

    status=0
    run_provider_check_compose 11m stop provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider proof: the fixture accepted the Job, but provider shutdown did not complete successfully.'
    status=0
    provider_status="$(run_bounded 30s docker wait "$provider_container")" || \
        status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider proof: provider shutdown returned, but the exact provider terminal status was not observed within 30 seconds.'
    [[ "$provider_status" == 0 ]] || fail \
        "Cannot complete provider proof: the provider exited with status $provider_status after completing the Job."
    if [[ "$provider_product_selection" == proart && "$scenario" == nominal ]]; then
        status=0
        run_bounded 30s docker kill --signal USR1 "$fixture_container" >/dev/null || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete provider proof: the drained ProArt fixture could not be released after provider shutdown.'
        status=0
        fixture_status="$(run_bounded 30s docker wait "$fixture_container")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete provider proof: the released ProArt fixture did not exit within 30 seconds.'
        [[ "$fixture_status" == 0 ]] || fail \
            "Cannot complete provider proof: the released ProArt fixture exited with status $fixture_status."
    fi
    for index in "${!runner_containers[@]}"; do
        service=${runner_services[$index]}
        wait_runner_provider_retirement "${runner_containers[$index]}" "$provider_container" \
            "${runner_roles_by_service[$service]}" latest 45
        status=0
        run_provider_check_compose 45s stop "$service" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete provider proof: $service child retirement was acknowledged, but its listening supervisor could not be stopped."
        status=0
        runner_status="$(
            run_bounded 45s docker wait "${runner_containers[$index]}"
        )" || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete provider proof: the provider exited cleanly, but ${runner_services[$index]} supervisor terminal status was not observed within 45 seconds."
        [[ "$runner_status" == 0 ]] || fail \
            "Cannot complete provider proof: ${runner_services[$index]} returned $runner_status after acknowledged child retirement and explicit supervisor stop; expected status 0."
    done
    if [[ "$scenario" == g01-start-replay ]]; then
        local final_start_logs
        status=0
        final_start_logs="$(run_bounded 30s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete G01 start replay proof: bounded final-runner logs could not verify exactly one prediction for the next Job.'
        verify_g01_prediction_count 1 "$final_start_logs"
    fi
)

resolve_initialized_deployment() {
    local -n resolved_deployment=$1
    local selected inventory
    local -a choices=()
    if [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" != 'command line' ]]; then
        inventory="$(list_initialized_deployments "$repo_root")" || return
        [[ -z "$inventory" ]] || mapfile -t choices <<< "$inventory"
        ((${#choices[@]} > 0)) || {
            operator_input_error \
                'No initialized provider deployment is available for selection.' \
                'Run: make provider/deployment/init DEPLOYMENT=<name>'
            return 2
        }
    fi
    resolve_operator_input selected DEPLOYMENT \
        "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" \
        "${choices[@]}" || return
    validate_deployment_name "$selected" || return
    require_initialized_deployment "$repo_root" "$selected" || return
    resolved_deployment=$selected
}

read_runner_compose_variables() {
    local -n variables_output=$1
    local shared_compose=$2 target_compose=$3 status=0
    # The target overlay declares whether GPU selection is part of this
    # runtime. Reading Compose's normalized inputs keeps target names out of
    # the operator policy.
    variables_output="$(
        run_bounded 30s docker compose \
            --project-directory "$repo_root" \
            -f "$shared_compose" -f "$target_compose" \
            config --variables
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || return "$status"
}

compose_requires_variable() {
    local -n required_output=$1
    local compose_variables=$2 expected=$3
    local variable_name variable_required rest
    read -r variable_name variable_required rest <<< "$compose_variables"
    [[ "$variable_name" == NAME && "$variable_required" == REQUIRED ]] ||
        fail 'Docker Compose returned an unrecognized variable inventory for the selected runner'
    required_output=0
    while read -r variable_name variable_required rest; do
        if [[ "$variable_name" == "$expected" && \
            "$variable_required" == true ]]; then
            required_output=1
        fi
    done <<< "${compose_variables#*$'\n'}"
}

require_gpu_uuid() {
    [[ "$1" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
        fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
}

read_nvidia_gpu_inventory() {
    local -n inventory_output=$1
    local status=0
    inventory_output=
    command -v nvidia-smi >/dev/null 2>&1 || return 0
    inventory_output="$(
        run_bounded 10s nvidia-smi \
            --query-gpu=uuid --format=csv,noheader 2>/dev/null
    )" || status=$?
    (( status != 130 && status != 143 )) || exit "$status"
    (( status == 0 )) || inventory_output=
}

select_interactive_gpu_device() {
    local -n selected_output=$1
    local inventory candidate
    local -a choices=()
    read_nvidia_gpu_inventory inventory
    while IFS= read -r candidate; do
        [[ "$candidate" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
            continue
        choices+=("$candidate")
    done <<< "$inventory"
    resolve_operator_input selected_output GPU_DEVICE '' '' "${choices[@]}"
}

resolve_runner_gpu_device() {
    local -n selected_output=$1
    local shared=$2 target=$3 environment=$4 origin=$5 input=$6
    local variables required selected=
    read_runner_compose_variables variables "$shared" "$target" || return
    compose_requires_variable required "$variables" "$environment"

    if [[ "$origin" == 'command line' ]]; then
        (( required == 1 )) ||
            fail 'GPU_DEVICE is not used by the selected runner target'
        selected=$input
    elif (( required == 1 )); then
        select_interactive_gpu_device selected || exit $?
    fi
    (( required == 0 )) || require_gpu_uuid "$selected"
    selected_output=$selected
}

resolve_configured_gpu_device() {
    local -n selected_output=$1
    local shared=$2 target=$3 environment=$4 configured=$5
    local variables required
    read_runner_compose_variables variables "$shared" "$target" || return
    compose_requires_variable required "$variables" "$environment"
    (( required == 1 )) || [[ -z "$configured" ]] ||
        fail 'gpu_device is not used by the selected runner target'
    (( required == 0 )) || require_gpu_uuid "$configured"
    selected_output=$configured
}

select_configured_runner_gpu_device() {
    local runner=$1 target=$2 gpu_environment=$3 configured=$4
    local runner_root="$repo_root/models/$runner/runner"
    local shared_compose="$runner_root/serve.compose.yml"
    local target_compose="$runner_root/targets/$target/serve.compose.yml"
    require_source_file "$shared_compose"
    require_source_file "$target_compose"

    local selected_device
    resolve_configured_gpu_device selected_device \
        "$shared_compose" "$target_compose" "$gpu_environment" "$configured" ||
        return
    printf '%s\n' "$selected_device"
}

export_frozen_provider_inputs() {
    local deployment=$1 provider_image=$2 platform=$3 bundle=$4
    export IMAGE_PLATFORM="$platform" PROVIDER_IMAGE_REF="$provider_image"
    export PROVIDER_CONFIG_PATH="$bundle/config/provider.toml"
    export PROVIDER_DEPLOYMENT="$deployment"
    export PROVIDER_STOP_GRACE_SECONDS="$provider_stop_grace_seconds"
    export PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS="$provider_maximum_shutdown_drain_seconds"
    export PROVIDER_STARTUP_WAIT_SECONDS="$provider_startup_wait_seconds"
}

append_frozen_product_compose_files() {
    local targets_name=$1 images_name=$2 gpus_name=$3 bundle=$4 files_name=$5
    local -n files=$files_name
    visit_runner_backed_implementations append_frozen_implementation_runner \
        "$targets_name" "$gpus_name" \
        "$images_name" "$files_name" || return
    require_source_file "$provider_compose" || return
    files+=(-f "$provider_compose")
    visit_provider_implementations append_frozen_implementation_provider \
        "$bundle" "$files_name" || return
    require_source_file "$provider_deployment_compose" || return
    files+=(-f "$provider_deployment_compose")
}

render_deployment_composition() (
    [[ $# -eq 8 || $# -eq 9 ]] || fail \
        'selected deployment renderer received incomplete inputs'
    local deployment=$1 provider_image=$2 platform=$3 bundle=$4
    local targets_name=$5 images_name=$6 gpus_name=$7 delivery_overlay=$8
    local compose_project=${9:-$deployment_project_prefix-$deployment}
    local -a compose_files=()
    export_frozen_provider_inputs \
        "$deployment" "$provider_image" "$platform" "$bundle" || return
    append_frozen_product_compose_files \
        "$targets_name" "$images_name" "$gpus_name" "$bundle" compose_files || return
    require_source_file "$delivery_overlay" || return
    compose_files+=(-f "$delivery_overlay")
    render_selected_compose_files "$deployment" compose_files "$compose_project"
)

freeze_implementation_input_bundle() {
    local key=$1 _manifest=$2 live_config=$3 secret_root=$4 stage=$5 provider_host_uid=$6
    freeze_provider_input_file \
        "$live_config/implementations/$key.toml" \
        "$stage/config/implementations/$key.toml" || return
    freeze_provider_input_directory \
        "$secret_root/implementations/$key" \
        "$stage/secrets/implementations/$key" "$provider_host_uid"
}

run_provider_input_helper() {
    local deployment=$1 project=$2 image=$3 stage=$4 mode=$5 runtime_bundle=$6
    local helper_uid=${7:-0} helper_gid=${8:-0}
    local validator="$project-startup-validation" status=0 path
    local -a arguments=(provider-inputs paths /input/provider-api.toml "$operator_home/.local/share/nmr/credentials")
    local -a mounts=(--mount "type=bind,src=$stage/.inputs/provider-api.toml,dst=/input/provider-api.toml,readonly")
    if [[ "$mode" == capture ]]; then
        local live_config="$repo_root/config/deployments/$deployment"
        local api_config="$repo_root/secrets/deployments/$deployment/api.toml"
        [[ -f "$api_config" && ! -L "$api_config" ]] || fail \
            'Cannot freeze provider inputs: the private provider API settings file is missing or is not a regular file.'
        arguments=(provider-inputs capture /input/provider-policy.toml /input/provider-api.toml /output)
        mounts=(--mount "type=bind,src=$live_config/provider.toml,dst=/input/provider-policy.toml,readonly" \
            --mount "type=bind,src=$api_config,dst=/input/provider-api.toml,readonly" \
            --mount "type=bind,src=$stage/.inputs,dst=/output")
    elif [[ "$mode" == identity ]]; then
        local -a selected_paths=()
        mapfile -d '' -t selected_paths < "$stage/.inputs/paths"
        path=${selected_paths[0]}
        [[ -f "$path" && ! -L "$path" ]] || fail \
            'Cannot admit provider signing identity: the selected credential is missing, a symlink or not a regular file. No provider was stopped.'
        arguments=(provider-inputs identity /input/signing-credential.json)
        mounts=(--mount "type=bind,src=$path,dst=/input/signing-credential.json,readonly")
    elif [[ "$mode" == freeze ]]; then
        arguments=(provider-inputs freeze /input/provider-policy.toml /input/provider-api.toml /output "$runtime_bundle"
            "$operator_home/.local/share/nmr/credentials" /input/signing-identity.json)
        mounts+=(--mount "type=bind,src=$stage/.inputs/provider-policy.toml,dst=/input/provider-policy.toml,readonly" \
            --mount "type=bind,src=$stage/.inputs/signing-identity.json,dst=/input/signing-identity.json,readonly" \
            --mount "type=bind,src=$stage/config,dst=/output/config" \
            --mount "type=bind,src=$stage/secrets,dst=/output/secrets")
        local -a selected_paths=()
        mapfile -d '' -t selected_paths < "$stage/.inputs/paths"
        for path in "${selected_paths[@]:1}"; do
            [[ -f "$path" && ! -L "$path" ]] || fail \
                'Cannot freeze the selected API inputs: a credential or CA certificate is not a regular non-symlink file.'
            mounts+=(--mount "type=bind,src=$path,dst=/grants$path,readonly")
        done
    elif [[ "$mode" == finalize ]]; then
        arguments=(provider-inputs finalize /output/config /output/secrets "$provider_secret_uid" "$provider_secret_uid")
        mounts=(--mount "type=bind,src=$stage/config,dst=/output/config" \
            --mount "type=bind,src=$stage/secrets,dst=/output/secrets")
    fi
    reconcile_owned_provider_validation_container "$deployment" "$project" "$validator"
    bundle_may_be_referenced=1
    local -a capabilities=(--cap-drop ALL)
    local helper_identity="$helper_uid:$helper_gid"
    if [[ "$mode" == finalize ]]; then
        capabilities+=(--cap-add CHOWN)
    fi
    run_bounded 60s docker run --pull never --rm --name "$validator" \
        --label "com.docker.compose.project=$project" \
        --label com.docker.compose.service=provider \
        --label com.docker.compose.oneoff=True \
        --label "com.docker.compose.project.working_dir=$repo_root" \
        --label "io.magnet.deployment=$deployment" \
        --label "io.magnet.operation=$provider_validation_operation" \
        --network none --read-only --user "$helper_identity" \
        "${capabilities[@]}" --security-opt no-new-privileges:true \
        --pids-limit 32 --memory 128m --memory-swap 128m --cpus 0.5 \
        "${mounts[@]}" "$image" "${arguments[@]}" || status=$?
    # A timed-out Docker client does not retire the writer. Reconcile its full
    # owner receipt before allowing the caller to remove unpublished inputs.
    reconcile_owned_provider_validation_container "$deployment" "$project" "$validator"
    bundle_may_be_referenced=0
    return "$status"
}

require_shared_socket_volumes() {
    local composition=$1 selected volume observed status=0
    selected="$(python3 -B -P -c '
import json, re, sys
try:
    volumes = json.load(open(sys.argv[1], encoding="utf-8"))["volumes"]
    if len(volumes) != 2:
        raise ValueError()
    for item in volumes.values():
        name = item["name"]
        if item.get("external") is not True or not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise ValueError()
        print(name)
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    sys.exit(1)
' "$composition")" || fail \
        'Cannot use shared sockets: the selected shared-volume grants could not be read. No existing provider was stopped.'
    while IFS= read -r volume; do
        status=0
        observed="$(run_bounded 60s docker volume inspect --format '{{.Name}}' "$volume")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot use shared sockets: a selected shared volume is unavailable. Start the shared services first. No existing provider was stopped.'
        [[ "$observed" == "$volume" ]] || fail \
            'Cannot use shared sockets: Docker did not confirm the selected volume. No existing provider was stopped.'
    done <<< "$selected"
}

stage_deployment_input_bundle() {
    local -n stage_output=$1 bundle_output=$2
    local deployment=$3 provider_image=$4
    local secret_root="$repo_root/secrets/deployments/$deployment"
    local bundle_root="$secret_root/bundles"
    local live_config="$repo_root/config/deployments/$deployment"
    local helper_uid helper_gid provider_host_uid provider_host_gid
    local -a identity_map=()
    command -v setfacl >/dev/null && command -v getfacl >/dev/null || fail \
        'Cannot freeze provider inputs: host commands setfacl and getfacl are required to grant the mapped provider access to private directories; install the acl package.'
    if [[ -e "$bundle_root" || -L "$bundle_root" ]]; then
        [[ -d "$bundle_root" && ! -L "$bundle_root" ]] ||
            fail "provider input bundle root is not a regular directory: $bundle_root"
    else
        install -d -m 0700 -- "$bundle_root" || return
    fi
    [[ "$(stat -Lc '%u %a' -- "$bundle_root")" == "$operator_uid 700" ]] ||
        fail "provider input bundle root must be operator-owned mode 0700: $bundle_root"

    selected_engine_identity_map identity_map "$provider_image" 'provider input staging' \
        "$operator_uid" "$operator_gid" "$provider_secret_uid" "$provider_secret_uid" || return
    helper_uid=${identity_map[0]} helper_gid=${identity_map[1]}
    provider_host_uid=${identity_map[2]} provider_host_gid=${identity_map[3]}
    [[ "$helper_uid" =~ ^(0|[1-9][0-9]*)$ && \
        "$helper_gid" =~ ^(0|[1-9][0-9]*)$ && \
        "$provider_host_uid" =~ ^(0|[1-9][0-9]*)$ && \
        "$provider_host_gid" =~ ^(0|[1-9][0-9]*)$ ]] || fail \
            'Cannot freeze provider inputs: the selected engine returned malformed UID/GID mappings. No private input was captured.'

    stage_output="$(mktemp -d "$bundle_root/.staging.XXXXXXXXXX")" || return
    bundle_output="$bundle_root/generation-${stage_output##*.staging.}"
    install -d -m 0700 -- "$stage_output/config/implementations" \
        "$stage_output/secrets/implementations" "$stage_output/.inputs" || return
    run_provider_input_helper "$deployment" "$deployment_project_prefix-$deployment" \
        "$provider_image" "$stage_output" capture "$bundle_output" \
        "$helper_uid" "$helper_gid" || return
    run_provider_input_helper "$deployment" "$deployment_project_prefix-$deployment" \
        "$provider_image" "$stage_output" paths "$bundle_output" \
        "$helper_uid" "$helper_gid" \
        > "$stage_output/.inputs/paths" || return
    run_provider_input_helper "$deployment" "$deployment_project_prefix-$deployment" \
        "$provider_image" "$stage_output" identity "$bundle_output" \
        "$provider_secret_uid" "$provider_secret_uid" \
        > "$stage_output/.inputs/signing-identity.json" || return
    run_provider_input_helper "$deployment" "$deployment_project_prefix-$deployment" \
        "$provider_image" "$stage_output" freeze "$bundle_output" \
        "$helper_uid" "$helper_gid" || return
    rm -rf -- "$stage_output/.inputs" || return
    freeze_provider_input_file \
        "$live_config/deployment.toml" \
        "$stage_output/config/deployment.toml" || return
    visit_provider_implementations freeze_implementation_input_bundle \
        "$live_config" "$secret_root" "$stage_output" "$provider_host_uid" || return
    run_provider_input_helper "$deployment" "$deployment_project_prefix-$deployment" \
        "$provider_image" "$stage_output" finalize "$bundle_output" \
        "$helper_uid" "$helper_gid" || return
    provider_input_apply_directory_acl "$stage_output/secrets" "$provider_host_uid" || return
    provider_input_apply_directory_acl "$stage_output/secrets/implementations" "$provider_host_uid" || return
}

publish_deployment_input_bundle() {
    local stage=$1 bundle=$2
    chmod 0500 -- "$stage" "$stage/config" "$stage/config/implementations" || return
    provider_input_set_directory_tree_mode "$stage/secrets" 0550 || return
    sync -f "$stage" || return
    mv -T -- "$stage" "$bundle" || return
    sync -f "${bundle%/*}"
}

remove_deployment_input_tree() {
    local secret_root=$1 path=$2 bundle_root="$1/bundles"
    [[ "$path" == "$bundle_root"/.staging.* || \
        "$path" == "$bundle_root"/generation-* ]] ||
        fail "refusing to remove an unrecognized provider input path: $path"
    if [[ -L "$path" ]]; then
        rm -f -- "$path"
        return
    fi
    [[ -d "$path" ]] ||
        fail "refusing to remove a non-directory provider input path: $path"
    provider_input_set_directory_tree_mode "$path" u+rwx || return
    rm -rf -- "$path"
}

prune_superseded_input_bundles() (
    local secret_root=$1 current=$2 bundle_root="$1/bundles"
    shopt -s nullglob
    local path candidates=(
        "$bundle_root"/.staging.*
        "$bundle_root"/generation-*
    )
    for path in "${candidates[@]}"; do
        [[ "$path" == "$current" ]] && continue
        remove_deployment_input_tree "$secret_root" "$path" || return
    done
)

# Old API route volumes are owned by the deployment, but not by the runner
# reconciliation. Retire only volumes proved by a superseded frozen plan.
retire_superseded_api_volumes() {
    local deployment=$1 project=$2 secret_root=$3 current=$4 composition=$5
    local current_plan old_plan bundle candidates row logical volume inventory receipt original_receipt owner observed label driver options created extra status
    status=0
    current_plan="$(run_captured_deployment_compose 60s "$project" "$composition" config --format json)" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot retire the old API route: the current deployment plan could not be read. The new provider may already be serving; old inputs were retained.'
    for bundle in "$secret_root"/bundles/generation-*; do
        [[ -e "$bundle" || -L "$bundle" ]] || continue
        [[ "$bundle" != "$current" ]] || continue
        [[ -d "$bundle" && ! -L "$bundle" && -f "$bundle/compose.yml" && ! -L "$bundle/compose.yml" ]] || fail \
            'Cannot retire the old API route: a retained deployment plan is missing or is not a regular file. The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.'
        status=0
        old_plan="$(run_captured_deployment_compose 60s "$project" "$bundle/compose.yml" config --format json)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot retire the old API route: a retained deployment plan could not be read. The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.'
        status=0
        candidates="$(printf '%s\0%s' "$old_plan" "$current_plan" | python3 -B -P -c '
import json, re, sys
project, deployment = sys.argv[1:]
try:
    old, current = (json.loads(value) for value in sys.stdin.buffer.read().split(b"\0"))
    services, volumes = old["services"], old["volumes"]
    if "api" not in services and "api-init" not in services:
        sys.exit(0)
    sources, bindings = [], []
    for name, role in (("api", "proxy"), ("api-init", "initializer")):
        service = services[name]
        labels = service["labels"]
        if (labels.get("org.nmr-provider-tools.route") != project
            or labels.get("org.nmr-provider-tools.route-role") != role
            or labels.get("io.magnet.deployment") != deployment):
            raise ValueError()
        bindings.append(labels.get("org.nmr-provider-tools.binding"))
        mounts = [mount for mount in service["volumes"] if mount.get("target") == "/route"]
        if len(mounts) != 1 or mounts[0].get("type") != "volume":
            raise ValueError()
        sources.append(mounts[0]["source"])
    if not bindings[0] or bindings[0] != bindings[1] or sources[0] != sources[1]:
        raise ValueError()
    logical = sources[0]
    declaration = volumes[logical]
    name = declaration["name"]
    if (declaration.get("external", False) or declaration.get("labels", {}).get("io.magnet.deployment") != deployment
        or not all(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value) for value in (logical, name))):
        raise ValueError()
    current_names = {value["name"] for value in current.get("volumes", {}).values()}
    if name not in current_names:
        print(logical + "\t" + name)
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
' "$project" "$deployment")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot retire the old API route: its frozen ownership or volume declaration could not be admitted.' \
            'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
            "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        while IFS= read -r row; do
            [[ -n "$row" ]] || continue
            IFS=$'\t' read -r logical volume extra <<< "$row"
            [[ -n "$logical" && -n "$volume" && -z "${extra:-}" ]] || fail \
                'Cannot retire the old API route: its volume identity is malformed. The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.'
            status=0
            inventory="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot retire the old API route: Docker volume inventory is unavailable. The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.'
            compose_inventory_contains "$inventory" "$volume" || continue
            status=0
            receipt="$(run_bounded 60s docker volume inspect --format $'{{index .Labels "com.docker.compose.project"}}\t{{index .Labels "com.docker.compose.volume"}}\t{{index .Labels "io.magnet.deployment"}}\t{{.Driver}}\t{{json .Options}}\t{{.CreatedAt}}' "$volume")" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                "Cannot retire old API volume $volume: inspection failed (command exit $status)." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            original_receipt=$receipt
            IFS=$'\t' read -r owner observed label driver options created extra <<< "$receipt"
            [[ "$owner" == "$project" && "$observed" == "$logical" && "$label" == "$deployment" && "$driver" == local && ( "$options" == '{}' || "$options" == null ) && -n "$created" && -z "${extra:-}" ]] || fail \
                "Cannot retire old API volume $volume: its ownership or settings could not be verified." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            status=0
            receipt="$(run_bounded 60s docker ps -aq --no-trunc --filter "volume=$volume")" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                "Cannot retire old API volume $volume: Docker could not inspect its borrowers (exit $status)." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            [[ -z "$receipt" ]] || fail \
                "Cannot retire old API volume $volume: a container still holds it." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            status=0
            receipt="$(run_bounded 60s docker volume inspect --format $'{{index .Labels "com.docker.compose.project"}}\t{{index .Labels "com.docker.compose.volume"}}\t{{index .Labels "io.magnet.deployment"}}\t{{.Driver}}\t{{json .Options}}\t{{.CreatedAt}}' "$volume")" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                "Cannot retire old API volume $volume: its ownership could not be rechecked (command exit $status)." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            [[ "$receipt" == "$original_receipt" ]] || fail \
                "Cannot retire old API volume $volume: its ownership or settings changed during inspection." \
                'The new provider may already be serving; old inputs were retained and earlier API volumes may already have been removed.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            status=0
            api_volume_removal_attempted=1
            run_bounded 60s docker volume rm "$volume" >/dev/null || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                "Cannot confirm removal of old API volume $volume (command exit $status)." \
                'The new provider may already be serving; this and earlier API volumes may have been removed, and old inputs were retained.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            status=0
            inventory="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot confirm old API volume removal: Docker volume inventory is unavailable. The new provider may already be serving; this and earlier API volumes may have been removed, and old inputs were retained.'
            ! compose_inventory_contains "$inventory" "$volume" || fail \
                'Cannot confirm old API volume removal: Docker still lists it. The new provider may already be serving; earlier API volumes may have been removed, and old inputs were retained.'
        done <<< "$candidates"
    done
}

render_selected_compose_files() {
    local deployment=$1
    local -n files=$2
    local compose_project=${3:-$deployment_project_prefix-$deployment}
    local rendered status=0
    rendered="$(run_bounded 60s docker compose \
        -p "$compose_project" \
        --project-directory "$repo_root" "${files[@]}" config)" || status=$?
    (( status == 0 )) || return "$status"
    [[ -n "$rendered" ]] || fail \
        'Cannot render the selected provider deployment: Docker Compose returned an empty composition. No runtime state was changed.'
    printf '%s\n' "$rendered"
}

append_frozen_implementation_runner() {
    local key=$1 _manifest=$2 runner=$3 targets_name=$4 gpus_name=$5
    local images_name=$6 files_name=$7
    local -n targets=$targets_name gpus=$gpus_name images=$images_name
    local target=${targets[$key]} gpu=${gpus[$key]}
    local image_environment gpu_environment
    read_runner_compose_environments \
        image_environment gpu_environment "$runner"
    export_runner_compose_inputs "$image_environment" "${images[$key]}" \
        "$gpu_environment" "$gpu" || return
    append_runner_compose_files "$files_name" "$runner" "$target"
}

append_frozen_implementation_provider() {
    local key=$1 manifest=$2 bundle=$3 files_name=$4
    local binding_environment secret_environment
    local -n files=$files_name
    implementation_binding_config_environment binding_environment "$key"
    implementation_secret_root_environment secret_environment "$key"
    export "$binding_environment=$bundle/config/implementations/$key.toml" || return
    export "$secret_environment=$bundle/secrets/implementations/$key" || return
    files+=(-f "${manifest%/*}/provider.compose.yml")
}

read_preview_revision() {
    local -n revision_output=$1
    local status=0
    revision_output="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        'Cannot render provider deployment config: Git could not identify the committed checkout revision.'
    [[ "$revision_output" =~ ^[0-9a-f]{40}$ ]] || fail \
        'Cannot render provider deployment config: Git returned a malformed checkout revision.'
}

resolve_preview_provider_image() {
    local -n image_output=$1
    local revision=$2 platform=$3 input_id status=0
    input_id="$(
        "$image_build_inputs" id provider "$revision" "$platform" "$provider_product_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: committed provider inputs could not be identified.'
    local tag
    tag="$("$local_image_reference" provider "$input_id")" || return
    image_output="$("$image_identity_resolver" provider "$tag" "$input_id")" || return
}

retain_preview_runner_image() {
    local key=$1 _manifest=$2 runner=$3 targets_name=$4 revision=$5 platform=$6 output_name=$7
    local -n targets=$targets_name output=$output_name
    resolve_preview_runner_image "output[$key]" "$runner" "${targets[$key]}" "$revision" "$platform"
}

render_deployment_config() (
    local platform=${IMAGE_PLATFORM:-} deployment revision provider_image
    resolve_initialized_deployment deployment || exit $?
    load_deployment_product_declaration "$deployment" || exit $?
    local project="$deployment_project_prefix-$deployment"
    acquire_runtime_lock "$project" "provider config preview for DEPLOYMENT=$deployment"
    local secret_directory="$repo_root/secrets/deployments/$deployment" secret_lock_fd
    source "$repo_root/scripts/provider-secret-access.sh"
    local lock_status=0
    provider_secret_lock_directory "$secret_directory" secret_lock_fd || lock_status=$?
    (( lock_status != 130 && lock_status != 143 )) || exit "$lock_status"
    (( lock_status == 0 )) || fail \
        'Cannot preview provider config: the deployment input lock could not be acquired. No service was changed.'
    read_preview_revision revision
    resolve_preview_provider_image provider_image "$revision" "$platform"
    local bundle_stage='' bundle_directory='' bundle_may_be_referenced=0
    cleanup_preview() {
        local status=$?
        trap - EXIT
        if (( bundle_may_be_referenced )); then
            printf 'Preview inputs retained because a helper may reference them: %s\n' "$bundle_stage" >&2
        elif [[ -n "$bundle_stage" ]]; then
            remove_deployment_input_tree "$secret_directory" "$bundle_stage" || {
                (( status != 0 )) || status=1
            }
        fi
        exit "$status"
    }
    trap cleanup_preview EXIT
    stage_deployment_input_bundle bundle_stage bundle_directory "$deployment" "$provider_image"
    local targets="$bundle_stage/config/deployment.toml" rendered
    local -A selected_targets=() selected_gpus=() runner_images=()
    require_deployment_targets "$targets"
    visit_runner_backed_implementations retain_runner_selection \
        "$targets" selected_targets selected_gpus
    visit_runner_backed_implementations retain_preview_runner_image \
        selected_targets "$revision" "$platform" runner_images
    rendered="$(render_deployment_composition \
        "$deployment" "$provider_image" "$platform" "$bundle_directory" \
        selected_targets runner_images selected_gpus "$bundle_stage/config/delivery.compose.json")"
    remove_deployment_input_tree "$secret_directory" "$bundle_stage"
    bundle_stage=''
    printf '%s\n' 'Preview only: captured private input paths are removed after rendering.' >&2
    printf '%s\n' "$rendered"
)

require_deployment_resource_ownership() {
    local deployment=$1 project=$2
    local snapshot status=0
    snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --format '{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.ID}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin provider replacement: Docker could not inspect targeted services in project $project. No existing provider was stopped."

    local row service oneoff container_id checkout observed_deployment extra
    local -A service_counts=()
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r service oneoff container_id checkout \
            observed_deployment extra <<< "$row"
        [[ "$service" =~ ^[a-z0-9][a-z0-9_.-]*$ && \
            "$oneoff" == False && \
            "$container_id" =~ ^[0-9a-f]{64}$ && \
            "$checkout" == "$repo_root" && \
            "$observed_deployment" == "$deployment" && \
            -z "${extra:-}" ]] || fail \
                "Cannot begin provider replacement: project $project contains a one-off, malformed, or foreign container outside the owned durable topology." \
                'No existing provider was stopped.'
        # These receipts establish mutation authority. The frozen Compose plan,
        # not a historical service-name list, decides which owned services
        # survive reconciliation after the provider stops.
        ((service_counts[$service] += 1))
        (( service_counts[$service] <= 1 )) || fail \
            "Cannot begin provider replacement: the project has multiple durable $service services. No existing provider was stopped."
    done <<< "$snapshot"

    status=0
    snapshot="$(
        run_bounded 60s docker volume ls \
            --filter "name=${project}_" \
            --format '{{.Name}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.volume"}}\t{{.Label "io.magnet.deployment"}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin provider replacement: Docker could not inspect retained volumes in project $project. No existing provider was stopped."

    local volume_name volume_project logical observed_volume_deployment expected
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r volume_name volume_project logical \
            observed_volume_deployment extra <<< "$row"
        if [[ "$volume_name" == "${project}_provider-lifetime" ]]; then
            expected=provider-lifetime
        elif [[ "$volume_name" == "${project}_${logical}" ]] && \
            { product_declares_runner_volume "$logical"; }; then
            expected=$logical
        else
            continue
        fi
        [[ "$volume_project" == "$project" && \
            "$logical" == "$expected" && \
            "$observed_volume_deployment" == "$deployment" && \
            -z "${extra:-}" ]] || fail \
                "Cannot begin provider replacement: retained volume $volume_name is not owned by this deployment." \
                'No existing provider was stopped.'
    done <<< "$snapshot"
}

# A timed-out Compose client can leave its still-running --rm validator behind.
# Reconcile only that operation's complete receipt; a name collision alone must
# never become removal authority.
reconcile_owned_provider_validation_container() {
    local deployment=$1 project=$2 container_name=$3
    local operation=${4:-$provider_validation_operation}
    local purpose=${5:-provider startup validation}
    local record status=0
    record="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "name=^/${container_name}$" \
            --format '{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "io.magnet.operation"}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot reconcile $purpose: Docker could not inspect reserved container $container_name. No existing provider was stopped."
    [[ -n "$record" ]] || return 0

    local container_id observed_name observed_project service oneoff checkout
    local observed_deployment observed_operation extra
    IFS=$'\t' read -r container_id observed_name observed_project service \
        oneoff checkout observed_deployment observed_operation extra <<< "$record"
    [[ "$record" != *$'\n'* && \
        "$container_id" =~ ^[0-9a-f]{64}$ && \
        "$observed_name" == "$container_name" && \
        "$observed_project" == "$project" && \
        "$service" == provider && "$oneoff" == True && \
        "$checkout" == "$repo_root" && \
        "$observed_deployment" == "$deployment" && \
        "$observed_operation" == "$operation" && \
        -z "${extra:-}" ]] || fail \
            "Cannot reconcile $purpose: reserved container name $container_name is occupied by foreign or malformed state. No container was removed and no existing provider was stopped."

    local removal_status=0
    run_bounded 60s docker rm -f "$container_id" >/dev/null || \
        removal_status=$?
    if (( removal_status == 130 || removal_status == 143 )); then
        exit_external_failure "$removal_status" \
            "$purpose cleanup was interrupted; reserved container $container_name may remain. No existing provider was stopped." \
            'Rerun the same provider deployment operation to reconcile it.'
    fi

    local remaining
    status=0
    remaining="$(
        run_bounded 60s docker ps -aq --no-trunc \
            --filter "name=^/${container_name}$"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit_external_failure "$status" \
            "$purpose cleanup confirmation was interrupted; removal of reserved container $container_name is uncertain. No existing provider was stopped." \
            'Rerun the same provider deployment operation to reconcile it.'
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot reconcile $purpose: Docker could not confirm removal of $container_name. No existing provider was stopped."
    if [[ -n "$remaining" ]]; then
        (( removal_status != 0 )) || removal_status=2
        exit_external_failure "$removal_status" \
            "Cannot reconcile $purpose: reserved container $container_name remains after removal was requested. No existing provider was stopped."
    fi
}

# Derive the validation namespace even when a retained snapshot is missing;
# the freezer receives this exact value for its route projection.
validation_project_for_bundle() {
    local project=$1 bundle=$2 suffix
    suffix="$(printf '%s' "${bundle##*/}" | od -An -v -tx1 | tr -d ' \n')" || return
    [[ -n "$suffix" && "$suffix" =~ ^[0-9a-f]+$ ]] || return 1
    printf '%s-%s\n' "$project" "$suffix"
}

reconcile_validation_route() {
    local deployment=$1 project=$2 composition=$3
    local validator="$project-startup-validation" records row name owner label extra status=0
    local container service role binding image expected
    reconcile_owned_provider_validation_container "$deployment" "$project" "$validator"
    require_deployment_resource_ownership "$deployment" "$project"
    require_frozen_volume_ownership "$deployment" "$project" "$composition" 'No existing provider was stopped.'
    records="$(run_bounded 60s docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=$project" \
        --format '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "org.nmr-provider-tools.route-role"}}\t{{.Label "org.nmr-provider-tools.binding"}}')" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot reconcile the validation route: its containers could not be inspected. The incumbent was not stopped.'
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r container service role binding extra <<< "$row"
        [[ "$container" =~ ^[0-9a-f]{64}$ && ( "$role" == proxy || "$role" == initializer ) && \
            -n "$binding" && -z "${extra:-}" ]] || fail \
            'Cannot reconcile the validation route: a container lacks its route ownership receipt. The incumbent was not stopped.'
        image="$(run_bounded 60s docker inspect --format '{{.Image}}' "$container")" || fail \
            'Cannot reconcile the validation route: a container image could not be inspected. The incumbent was not stopped.'
        expected="$(api_route_service "$project" "$composition" "$deployment" "$image" "$role" "$binding")" || fail \
            'Cannot reconcile the validation route: its retained container does not match the frozen route. The incumbent was not stopped.'
        [[ "$service" == "$expected" ]] || fail \
            'Cannot reconcile the validation route: its service does not match the frozen route. The incumbent was not stopped.'
    done <<< "$records"
    records="$(run_bounded 60s docker volume ls \
        --filter "label=com.docker.compose.project=$project" \
        --format '{{.Name}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "io.magnet.deployment"}}')" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot reconcile the validation route: its volumes could not be inspected. The incumbent was not stopped.'
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r name owner label extra <<< "$row"
        [[ -n "$name" && "$owner" == "$project" && "$label" == "$deployment" && -z "${extra:-}" ]] || fail \
            'Cannot reconcile the validation route: a retained volume has missing or foreign ownership. The incumbent was not stopped.'
    done <<< "$records"
    status=0
    run_captured_deployment_compose 2m "$project" "$composition" \
        down --volumes --remove-orphans || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot reconcile the validation route: its containers and private volumes may remain. The incumbent was not stopped.'
    records="$(run_bounded 60s docker ps -aq --no-trunc \
        --filter "label=com.docker.compose.project=$project")" || status=$?
    (( status == 0 )) && [[ -z "$records" ]] || fail \
        'Cannot confirm validation route retirement: a container may remain. The incumbent was not stopped.'
    records="$(run_bounded 60s docker volume ls \
        --filter "label=com.docker.compose.project=$project" --format '{{.Name}}')" || status=$?
    (( status == 0 )) && [[ -z "$records" ]] || fail \
        'Cannot confirm validation route retirement: a private volume may remain. The incumbent was not stopped.'
}

reconcile_retained_validation_routes() {
    local deployment=$1 project=$2 root=$3 current=$4 bundle validation_project records status
    for bundle in "$root"/generation-*; do
        [[ ( -e "$bundle" || -L "$bundle" ) && "$bundle" != "$current" ]] || continue
        validation_project="$(validation_project_for_bundle "$project" "$bundle")" || return
        if [[ -d "$bundle" && ! -L "$bundle" && -f "$bundle/validation-route.compose.yml" && ! -L "$bundle/validation-route.compose.yml" ]]; then
            reconcile_validation_route "$deployment" "$validation_project" "$bundle/validation-route.compose.yml"
        else
            status=0
            records="$(run_bounded 60s docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$validation_project")" || status=$?
            (( status == 0 )) && [[ -z "$records" ]] || fail \
                'Cannot prune an earlier input generation: its validation project may still have containers.'
            records="$(run_bounded 60s docker volume ls --filter "label=com.docker.compose.project=$validation_project" --format '{{.Name}}')" || status=$?
            (( status == 0 )) && [[ -z "$records" ]] || fail \
                'Cannot prune an earlier input generation: its validation project may still have volumes.'
        fi
    done
}

require_frozen_volume_ownership() {
    local deployment=$1 project=$2 composition=$3 effect_state=$4 repair_mode=${5:-strict} rendered selected inventory logical actual driver options row receipt owner observed deployment_label actual_driver actual_options created extra status=0
    rendered="$(run_captured_deployment_compose 60s "$project" "$composition" config --format json)" || fail \
        'Cannot inspect frozen route volumes: Docker Compose could not read the plan.' "$effect_state"
    selected="$(printf '%s' "$rendered" | python3 -B -P -c '
import json, re, sys
try:
    volumes = json.load(sys.stdin).get("volumes", {})
    for logical, settings in volumes.items():
        if settings.get("external", False):
            continue
        actual = settings["name"]
        if not all(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value) for value in (logical, actual)):
            raise ValueError()
        driver = settings.get("driver")
        options = settings.get("driver_opts")
        if driver is None:
            driver = "local"
        if options is None:
            options = {}
        if (not isinstance(driver, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", driver)
            or not isinstance(options, dict)
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in options.items())):
            raise ValueError()
        print(logical + "\t" + actual + "\t" + driver + "\t" + json.dumps(options, sort_keys=True, separators=(",", ":")))
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
')" || fail 'Cannot inspect the frozen route volumes: its Compose plan is invalid.' "$effect_state"
    inventory="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot inspect frozen route volumes: Docker volume inventory is unavailable.' "$effect_state"
    while IFS=$'\t' read -r logical actual driver options extra; do
        [[ -n "$logical" && -n "$actual" && -n "$driver" && -n "$options" && -z "${extra:-}" ]] || continue
        compose_inventory_contains "$inventory" "$actual" || continue
        status=0
        receipt="$(run_bounded 60s docker volume inspect --format $'{{index .Labels "com.docker.compose.project"}}\t{{index .Labels "com.docker.compose.volume"}}\t{{index .Labels "io.magnet.deployment"}}\t{{.Driver}}\t{{json .Options}}\t{{.CreatedAt}}' "$actual")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot inspect a frozen route volume: Docker could not confirm its ownership.' "$effect_state"
        IFS=$'\t' read -r owner observed deployment_label actual_driver actual_options created extra <<< "$receipt"
        [[ "$owner" == "$project" && "$observed" == "$logical" && "$deployment_label" == "$deployment" && -n "$created" && -z "${extra:-}" ]] || fail \
            "Cannot use frozen route volume $actual: its ownership does not match this deployment." "$effect_state"
        status=0
        if [[ "$actual_driver" != "$driver" ]]; then
            status=1
        else
            python3 -B -P -c '
import json, sys
try:
    actual, expected = json.loads(sys.argv[1]), json.loads(sys.argv[2])
    if actual is None:
        actual = {}
    if type(actual) is not dict:
        sys.exit(1)
    if actual == expected:
        sys.exit(0)
    if all(value.get("type") == "tmpfs" and value.get("device") == "tmpfs" for value in (actual, expected)):
        sys.exit(4)
    sys.exit(1)
except (TypeError, ValueError):
    sys.exit(1)
' "$actual_options" "$options" || status=$?
        fi
        (( status != 130 && status != 143 )) || exit "$status"
        if (( status == 4 )) && [[ "$repair_mode" == repair-temporary && "$driver" == local && "$actual" == "${project}_${logical}" ]] && \
            { [[ "$logical" == provider-lifetime ]] || product_declares_runner_volume "$logical"; }; then
            repair_volume_names+=("$actual")
            repair_volume_logicals+=("$logical")
            repair_volume_receipts+=("$receipt")
            continue
        fi
        (( status == 0 )) || fail \
            "Cannot use deployment volume $actual: its driver or options do not match the selected configuration, or could not be verified." "$effect_state"
    done <<< "$selected"
}

admit_temporary_volume_borrowers() {
    local deployment=$1 project=$2 index volume logical allowed snapshot row id owner service checkout binding oneoff state extra status
    for index in "${!repair_volume_names[@]}"; do
        volume=${repair_volume_names[$index]}
        logical=${repair_volume_logicals[$index]}
        allowed=''
        [[ "$logical" != runner-session-* ]] || allowed="runner-${logical#runner-session-}"
        status=0
        snapshot="$(run_bounded 60s docker ps -a --no-trunc --filter "volume=$volume" \
            --format $'{{.ID}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.State}}')" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot repair temporary volume $volume: Docker could not inspect every attached container." \
            'No existing provider was stopped.'
        while IFS= read -r row; do
            [[ -n "$row" ]] || continue
            IFS=$'\t' read -r id owner service checkout binding oneoff state extra <<< "$row"
            [[ "$id" =~ ^[0-9a-f]{64}$ && "$owner" == "$project" && \
                "$checkout" == "$repo_root" && "$binding" == "$deployment" && \
                "$oneoff" == False && ( "$service" == provider || ( -n "$allowed" && "$service" == "$allowed" ) ) && \
                ( "$state" == running || "$state" == exited ) && -z "${extra:-}" ]] || fail \
                "Cannot repair temporary volume $volume: an attached container is foreign, ambiguous or not in a settled state." \
                'No existing provider was stopped; the volume was preserved.'
            if [[ -z "${repair_borrower_services[$id]+present}" ]]; then
                repair_borrower_ids+=("$id")
                repair_borrower_services[$id]=$service
            elif [[ "${repair_borrower_services[$id]}" != "$service" ]]; then
                fail "Cannot repair temporary volume $volume: container ownership changed during inspection." \
                    'No existing provider was stopped; the volume was preserved.'
            fi
        done <<< "$snapshot"
    done
}

repair_temporary_volumes() {
    local deployment=$1 project=$2 id service receipt owner observed checkout binding oneoff state code oom extra status index volume
    for id in "${repair_borrower_ids[@]}"; do
        service=${repair_borrower_services[$id]}
        status=0
        receipt="$(run_bounded 60s docker inspect --format $'{{index .Config.Labels "com.docker.compose.project"}}\t{{index .Config.Labels "com.docker.compose.service"}}\t{{index .Config.Labels "com.docker.compose.project.working_dir"}}\t{{index .Config.Labels "io.magnet.deployment"}}\t{{index .Config.Labels "com.docker.compose.oneoff"}}\t{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' "$id")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot repair temporary volumes: an original container could not be inspected after provider drain.' \
            'The provider is stopped or absent; temporary volumes were preserved.'
        IFS=$'\t' read -r owner observed checkout binding oneoff state code oom extra <<< "$receipt"
        [[ "$owner" == "$project" && "$observed" == "$service" && "$checkout" == "$repo_root" && \
            "$binding" == "$deployment" && "$oneoff" == False && -z "${extra:-}" ]] || fail \
                'Cannot repair temporary volumes: an original container no longer has the admitted ownership.' \
                'The provider is stopped or absent; temporary volumes were preserved.'
        if [[ "$service" != provider && "$state" == running ]]; then
            status=0
            run_bounded 2m docker stop --time -1 "$id" >/dev/null || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot repair temporary volumes: a runner stop did not complete.' \
                'The provider is stopped or absent; the runner may still be stopping and temporary volumes were preserved.'
            status=0
            receipt="$(run_bounded 60s docker inspect --format $'{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' "$id")" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot repair temporary volumes: the stopped runner could not be inspected.' \
                'The provider is stopped or absent; temporary volumes were preserved.'
            IFS=$'\t' read -r state code oom extra <<< "$receipt"
        fi
        [[ "$state" == exited && "$code" == 0 && "$oom" == false && -z "${extra:-}" ]] || fail \
            'Cannot repair temporary volumes: an original container did not exit cleanly.' \
            'The provider is stopped or absent; temporary volumes were preserved.'
    done
    for id in "${repair_borrower_ids[@]}"; do
        status=0
        receipt="$(run_bounded 60s docker inspect --format $'{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' "$id")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot repair temporary volumes: a stopped original container could not be re-inspected.' \
            'The provider is stopped or absent; temporary volumes were preserved. Earlier stopped containers may already have been removed.'
        [[ "$receipt" == $'exited\t0\tfalse' ]] || fail \
            'Cannot repair temporary volumes: an original container is no longer confirmed cleanly stopped.' \
            'The provider is stopped or absent; temporary volumes were preserved. Earlier stopped containers may already have been removed.'
        status=0
        repair_container_removal_attempted=1
        run_bounded 60s docker rm "$id" >/dev/null || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot repair temporary volumes: removal of a stopped original container was not confirmed.' \
            'The provider is stopped or absent; temporary volumes were preserved and container removal may have completed, including earlier removals.'
    done
    for index in "${!repair_volume_names[@]}"; do
        volume=${repair_volume_names[$index]}
        status=0
        receipt="$(run_bounded 60s docker ps -aq --no-trunc --filter "volume=$volume")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot repair temporary volume $volume: Docker could not inspect its attached containers." \
            'The provider is stopped or absent; this volume was preserved. Earlier temporary volumes may already have been removed.'
        [[ -z "$receipt" ]] || fail \
            "Cannot repair temporary volume $volume: Docker did not confirm that all containers released it." \
            'The provider is stopped or absent; this volume was preserved. Earlier temporary volumes may already have been removed.'
        status=0
        receipt="$(run_bounded 60s docker volume inspect --format $'{{index .Labels "com.docker.compose.project"}}\t{{index .Labels "com.docker.compose.volume"}}\t{{index .Labels "io.magnet.deployment"}}\t{{.Driver}}\t{{json .Options}}\t{{.CreatedAt}}' "$volume")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot repair temporary volume $volume: Docker could not inspect its original ownership and settings." \
            'The provider is stopped or absent; this volume was preserved. Earlier temporary volumes may already have been removed.'
        [[ "$receipt" == "${repair_volume_receipts[$index]}" ]] || fail \
            "Cannot repair temporary volume $volume: its original ownership or settings could not be reconfirmed." \
            'The provider is stopped or absent; this volume was preserved. Earlier temporary volumes may already have been removed.'
        status=0
        repair_volume_removal_attempted=1
        run_bounded 60s docker volume rm "$volume" >/dev/null || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete temporary volume repair: removal of $volume was not confirmed." \
            'The provider is stopped or absent; the volume may already have been removed. Inspect before retrying.'
        status=0
        receipt="$(run_bounded 60s docker volume ls --format '{{.Name}}')" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete temporary volume repair: Docker could not inspect the removal of $volume." \
            'The provider is stopped or absent; the volume may already have been removed. Inspect before retrying.'
        ! compose_inventory_contains "$receipt" "$volume" || fail \
            "Cannot complete temporary volume repair: Docker did not confirm removal of $volume." \
            'The provider is stopped or absent; the volume may already have been removed. Inspect before retrying.'
    done
}

api_route_service() {
    local project=$1 composition=$2 deployment=$3 image=$4 role=${5:-proxy} binding=${6:-} rendered
    rendered="$(run_captured_deployment_compose 60s "$project" "$composition" config --format json)" || return
    printf '%s' "$rendered" | python3 -B -P -c '
import json, sys
project, deployment, image, selected, expected_binding = sys.argv[1:]
try:
    services = json.load(sys.stdin)["services"]
    names = {"proxy": "api", "initializer": "api-init"}
    bindings = {}
    for role, name in names.items():
        service = services[name]
        labels = service.get("labels", {})
        if (labels.get("org.nmr-provider-tools.route-role") != role
            or labels.get("org.nmr-provider-tools.route") != project
            or labels.get("io.magnet.deployment") != deployment
            or service.get("image") != image):
            raise ValueError()
        bindings[role] = labels.get("org.nmr-provider-tools.binding")
    if not bindings["proxy"] or bindings["proxy"] != bindings["initializer"]:
        raise ValueError()
    dependency = services["api"].get("depends_on", {}).get("api-init", {})
    if dependency.get("condition") != "service_completed_successfully":
        raise ValueError()
    if expected_binding and bindings[selected] != expected_binding:
        raise ValueError()
    print(names[selected])
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)
' "$project" "$deployment" "$image" "$role" "$binding"
}

# Ownership was admitted before this call. Stop without an automatic kill,
# then require the exact incumbent's clean exit before changing its runners.
stop_provider_and_require_stable_stop() {
    local deployment=$1 project=$2 composition=$3
    local incumbent_record incumbent_id='' incumbent_state='' extra
    local status=0
    incumbent_record="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --filter 'label=com.docker.compose.service=provider' \
            --filter 'label=com.docker.compose.oneoff=False' \
            --format '{{.ID}}\t{{.State}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin the provider stop: Docker could not capture the incumbent provider state. No existing provider was stopped.'
    if [[ -n "$incumbent_record" ]]; then
        IFS=$'\t' read -r incumbent_id incumbent_state extra \
            <<< "$incumbent_record"
        [[ "$incumbent_record" != *$'\n'* && \
            "$incumbent_id" =~ ^[0-9a-f]{64}$ && \
            -z "${extra:-}" ]] || fail \
                'Cannot begin the provider stop: Docker returned a malformed incumbent provider record. No existing provider was stopped.'
        case "$incumbent_state" in
            created|exited|restarting|running) ;;
            dead|paused|removing) fail \
                "Cannot begin the provider stop while the incumbent provider is $incumbent_state. No existing provider was stopped." \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment" ;;
            *) fail \
                'Cannot begin the provider stop: Docker returned an unknown incumbent provider state. No existing provider was stopped.' ;;
        esac
    fi

    status=0
    run_captured_deployment_compose 11m "$project" "$composition" \
        stop --timeout -1 provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider replacement: provider stop was not confirmed; terminal-delivery state is uncertain and the provider may still be draining.' \
        'Runner reconciliation was not requested. Docker may already be stopping the provider and may keep waiting after this command ends; this request will not force-kill the provider.' \
        'Provider and runner states remain unconfirmed; inspect both before retrying.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    [[ -n "$incumbent_id" ]] || return 0
    require_stable_provider_stop "$deployment" "$incumbent_id" "$incumbent_state" \
        'provider replacement'
}

# A completed Engine stop is not an application drain receipt: inspect the
# exact incumbent before either replacement or teardown changes its runners.
require_stable_provider_stop() {
    local deployment=$1 incumbent_id=$2 incumbent_state=$3 operation=$4
    local stopped_record stopped_state stopped_exit_code stopped_oom_killed extra status=0
    stopped_record="$(
        run_bounded 60s docker inspect \
            --format $'{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' \
            "$incumbent_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot continue $operation: Docker did not confirm the captured provider's final state." \
        'No subsequent runner reconciliation, container removal or network removal was requested. Provider owner-session loss may independently stop its runners.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    IFS=$'\t' read -r stopped_state stopped_exit_code stopped_oom_killed \
        extra <<< "$stopped_record"
    [[ "$stopped_record" != *$'\n'* && \
        ( "$stopped_state" == created || "$stopped_state" == exited ) && \
        "$stopped_exit_code" =~ ^(0|[1-9][0-9]*)$ && \
        ( "$stopped_oom_killed" == false || "$stopped_oom_killed" == true ) && \
        -z "${extra:-}" ]] || fail \
            "Cannot continue $operation: Docker did not prove that the captured provider became stably non-running." \
            'No subsequent runner reconciliation, container removal or network removal was requested. Provider owner-session loss may independently stop its runners.' \
            "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    if [[ "$stopped_exit_code" != 0 || "$stopped_oom_killed" != false || \
        ( "$stopped_state" == created && "$incumbent_state" != created ) ]]; then
        fail \
            "Cannot continue $operation: Docker reports provider state $stopped_state, exit code $stopped_exit_code (OOM-killed: $stopped_oom_killed), so graceful drain was not proved." \
            'The provider is not running. No subsequent runner reconciliation, container removal or network removal was requested. Provider owner-session loss may independently stop its runners.' \
            'Inspect provider status and logs before retrying the deployment command.' \
            "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    fi
}

append_implementation_runner_service() {
    local key=$1 _manifest=$2 _runner=$3 services_name=$4 service
    local -n service_output=$services_name
    implementation_runner_service service "$key"
    service_output+=("$service")
}

verify_implementation_runner_image() {
    local key=$1 _manifest=$2 _runner=$3
    local project=$4 composition=$5 images_name=$6 deployment=$7 service
    local -n images=$images_name
    implementation_runner_service service "$key"
    require_running_service_image \
        "$project" "$composition" "$service" "${images[$key]}" \
        'The provider is stopped or absent; provider startup was not attempted.' \
        "$deployment"
}

reconcile_selected_runners() {
    local project=$1 composition=$2 images_name=$3 deployment=$4
    local -a services=()
    visit_runner_backed_implementations append_implementation_runner_service \
        services || return
    ((${#services[@]} > 0)) || return 0
    local status=0
    run_captured_deployment_compose 2m "$project" "$composition" \
        up -d --wait --wait-timeout "$provider_startup_wait_seconds" \
        --remove-orphans --no-deps --no-build --pull never \
        "${services[@]}" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider replacement: the provider stopped, but runner reconciliation did not complete.' \
        'The provider is stopped or absent; runner state may be partial.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    visit_runner_backed_implementations verify_implementation_runner_image \
        "$project" "$composition" "$images_name" "$deployment"
}

run_deployment_up() (
    hold_image_operation_lock "$repo_root"
    local repair_volume_removal_attempted=0
    local repair_container_removal_attempted=0
    local api_volume_removal_attempted=0
    local -a repair_volume_names=() repair_volume_logicals=() repair_volume_receipts=() repair_borrower_ids=()
    local -A repair_borrower_services=()
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin provider replacement: IMAGE_PLATFORM must be supplied by make as OS/architecture. No existing provider was stopped.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"

    local deployment
    resolve_initialized_deployment deployment || exit $?
    local -A selected_targets=() selected_gpus=() runner_images=()
    local status=0

    local project="$deployment_project_prefix-$deployment"
    acquire_runtime_lock "$project" \
        "provider deployment operation for DEPLOYMENT=$deployment"

    local secret_access="$repo_root/scripts/provider-secret-access.sh"
    local secret_directory="$repo_root/secrets/deployments/$deployment"
    require_source_file "$secret_access"
    require_source_directory "$secret_directory"
    # shellcheck source=scripts/provider-secret-access.sh
    source "$secret_access"
    local secret_lock_fd
    status=0
    provider_secret_lock_directory "$secret_directory" secret_lock_fd || status=$?
    case "$status" in
        0) ;;
        1) fail \
            'Cannot begin provider replacement: deployment secrets remained busy for 60 seconds. No existing provider was stopped.' ;;
        130|143) exit "$status" ;;
        *) exit_external_failure "$status" \
            'Cannot begin provider replacement: the deployment secret lock could not be acquired. No existing provider was stopped.' ;;
    esac

    local revision
    capture_clean_checkout_revision revision deployment-up
    load_deployment_product_declaration "$deployment" || exit $?

    local provider_input_id
    status=0
    provider_input_id="$(
        "$image_build_inputs" id provider "$revision" "$image_platform" "$provider_product_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: committed provider inputs could not be identified. No existing provider was stopped.'
    local provider_tag provider_image_id
    provider_tag="$("$local_image_reference" provider "$provider_input_id")"
    status=0
    provider_image_id="$(
        "$image_identity_resolver" provider "$provider_tag" "$provider_input_id"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: the required provider image is not ready locally. No existing provider was stopped.' \
        "Build it with: make provider/image/build PRODUCT=$provider_product_id"
    local provider_contract_inventory
    provider_contract_inventory="$(render_provider_contract_inventory)"
    require_provider_contract_inventory \
        "$provider_image_id" "$provider_contract_inventory"
    local bundle_stage='' bundle_directory='' composition_snapshot=''
    local validation_project='' validation_snapshot='' validation_started=0
    local bundle_may_be_referenced=0
    cleanup_deployment_up() {
        local operation_status=$? cleanup_status=0
        trap - EXIT
        if (( validation_started )); then
            if (reconcile_validation_route "$deployment" "$validation_project" "$validation_snapshot"); then
                validation_started=0
            else
                cleanup_status=$?
                printf '%s\n' 'Validation route cleanup is unconfirmed; its input generation remains retained.' >&2
            fi
        fi
        if [[ -n "$bundle_stage" && \
            ( -e "$bundle_stage" || -L "$bundle_stage" ) ]] && (( ! bundle_may_be_referenced )); then
            remove_deployment_input_tree \
                "$secret_directory" "$bundle_stage" || cleanup_status=$?
        elif (( ! bundle_may_be_referenced )) && \
            [[ -n "$bundle_directory" && \
                ( -e "$bundle_directory" || -L "$bundle_directory" ) ]]; then
            remove_deployment_input_tree \
                "$secret_directory" "$bundle_directory" || cleanup_status=$?
        fi
        if (( cleanup_status != 0 )); then
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                printf 'Provider input cleanup was interrupted; the private directory may remain: %s\n' \
                    "${bundle_stage:-$bundle_directory}" >&2 || true
                operation_status=$cleanup_status
            elif (( validation_started )); then
                printf 'Validation route cleanup remains unconfirmed; no input generation was removed: %s\n' \
                    "${bundle_stage:-$bundle_directory}" >&2 || true
            elif (( operation_status == 0 )); then
                printf 'Provider replacement reached healthy readiness, but unpublished input staging could not be removed: %s\n' \
                    "${bundle_stage:-$bundle_directory}" >&2 || true
            else
                printf 'Warning: could not remove unpublished provider inputs: %s\n' \
                    "${bundle_stage:-$bundle_directory}" >&2 || true
            fi
            (( operation_status != 0 )) || operation_status=$cleanup_status
        fi
        if (( operation_status == 0 )); then
            printf 'Provider deployment ready: DEPLOYMENT=%s provider=%s runners=%s inputs=%s\n' \
                "$deployment" "$provider_image_id" "${#runner_images[@]}" \
                "$bundle_directory" || \
                operation_status=$?
        elif (( bundle_may_be_referenced )); then
            printf 'Provider input bundle retained because a container may reference it: %s\n' \
                "${bundle_stage:-$bundle_directory}" >&2 || true
        fi
        if (( operation_status != 0 && repair_container_removal_attempted )); then
            printf '%s\n' \
                'Stopped original provider or runner containers may already have been removed.' >&2 || true
        fi
        if (( operation_status != 0 && repair_volume_removal_attempted )); then
            printf '%s\n' \
                'Temporary volume removal was requested; one or more volumes may have been removed, and recreation or provider startup may be incomplete.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment" >&2 || true
        fi
        if (( operation_status != 0 && api_volume_removal_attempted )); then
            printf '%s\n' \
                'Old API volume removal was requested; one or more volumes may have been removed. The new provider may already be serving, and old inputs were retained.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment" >&2 || true
        fi
        exit "$operation_status"
    }

    trap cleanup_deployment_up EXIT
    umask 077
    status=0
    stage_deployment_input_bundle \
        bundle_stage bundle_directory "$deployment" \
        "$provider_image_id" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: the selected provider inputs could not be frozen. No existing provider was stopped.'
    local targets="$bundle_stage/config/deployment.toml"
    require_deployment_targets "$targets"
    status=0
    visit_runner_backed_implementations retain_runner_selection \
        "$targets" selected_targets selected_gpus || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: Docker Compose could not inspect the selected runner inputs. No existing provider was stopped.'
    status=0
    visit_runner_backed_implementations resolve_implementation_runner_image \
        selected_targets \
        "$revision" "$image_platform" runner_images || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: one or more required runner images are not ready locally. No existing provider was stopped.'
    local rendered_composition
    status=0
    rendered_composition="$(
        render_deployment_composition \
            "$deployment" "$provider_image_id" "$image_platform" "$bundle_directory" \
            selected_targets runner_images selected_gpus "$bundle_stage/config/delivery.compose.json"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: Docker Compose could not render the selected deployment. No existing provider was stopped.'
    status=0
    freeze_compose_snapshot "$bundle_stage/compose.yml" "$rendered_composition" || \
        status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: the private Compose snapshot could not be frozen as one nonempty read-only regular file. No existing provider was stopped.'
    require_selected_compose_topology \
        "$project" "$bundle_stage/compose.yml"
    local validation_rendered
    validation_project="$(validation_project_for_bundle "$project" "$bundle_directory")" || fail \
        'Cannot begin provider replacement: the validation project identity could not be derived. No existing provider was stopped.'
    validation_rendered="$(render_deployment_composition \
        "$deployment" "$provider_image_id" "$image_platform" "$bundle_directory" \
        selected_targets runner_images selected_gpus "$bundle_stage/config/validation-route.compose.json" \
        "$validation_project")" || fail \
        'Cannot begin provider replacement: the validation route composition could not be rendered. No existing provider was stopped.'
    freeze_compose_snapshot "$bundle_stage/validation-route.compose.yml" "$validation_rendered" || fail \
        'Cannot begin provider replacement: the validation route snapshot could not be frozen. No existing provider was stopped.'
    require_shared_socket_volumes "$bundle_stage/config/delivery.compose.json"
    status=0
    publish_deployment_input_bundle \
        "$bundle_stage" "$bundle_directory" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: frozen provider inputs could not be published durably. No existing provider was stopped.'
    bundle_stage=''
    composition_snapshot="$bundle_directory/compose.yml"

    # Later lifecycle commands read only this merged plan, so source overlay or
    # image-tag changes cannot split one replacement across different inputs.
    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision deployment-up
    [[ "$confirmed_revision" == "$revision" ]] || fail \
        'Cannot begin provider replacement: the checkout revision changed while the deployment composition was selected. No existing provider was stopped.' \
        'Rerun the operation from the current clean checkout.'
    local validation_container="$validation_project-startup-validation"
    require_deployment_resource_ownership "$deployment" "$project"
    reconcile_retained_validation_routes "$deployment" "$project" \
        "$secret_directory/bundles" "$bundle_directory"

    status=0
    # A timed-out validator can survive its client. From this point onward the
    # generation stays available until container ownership can be inspected.
    bundle_may_be_referenced=1
    validation_snapshot="$bundle_directory/validation-route.compose.yml"
    validation_started=1
    reconcile_validation_route "$deployment" "$validation_project" "$validation_snapshot"
    require_shared_socket_volumes "$bundle_directory/config/delivery.compose.json"
    run_captured_deployment_compose 60s "$validation_project" "$validation_snapshot" \
        run --name "$validation_container" \
        --label "io.magnet.operation=$provider_validation_operation" \
        --rm --no-deps --no-TTY provider \
        validate-startup /run/config/magnet-provider/provider.toml \
        --maximum-shutdown-drain-seconds \
        "$provider_maximum_shutdown_drain_seconds" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: startup validation with the selected provider image did not complete successfully. No existing provider was stopped.' \
        "The reserved validator $validation_container, deployment network, or newly created empty retained volumes may remain." \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    # Use the same frozen candidate network, mounts and identity before the
    # incumbent is stopped. This signed read creates no Attempt or model work.
    status=0
    require_shared_socket_volumes "$bundle_directory/config/delivery.compose.json"
    run_captured_deployment_compose 60s "$validation_project" "$validation_snapshot" \
        run --name "$validation_container" \
        --label "io.magnet.operation=$provider_validation_operation" \
        --rm --no-deps --no-TTY provider \
        check-api /run/config/magnet-provider/provider.toml \
        --maximum-shutdown-drain-seconds \
        "$provider_maximum_shutdown_drain_seconds" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin provider replacement: a signed API read from the frozen candidate deployment did not complete successfully. No existing provider was stopped.' \
        "The reserved validator $validation_container, deployment network, or newly created empty retained volumes may remain." \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    # Successful --rm owns normal validator retirement. Re-admission proves
    # no foreign or one-off project container remains and any canonical
    # retained volumes still carry this deployment's ownership receipt.
    reconcile_validation_route "$deployment" "$validation_project" "$validation_snapshot"
    validation_started=0
    require_deployment_resource_ownership "$deployment" "$project"
    require_frozen_volume_ownership "$deployment" "$project" "$composition_snapshot" 'No existing provider was stopped.' repair-temporary
    admit_temporary_volume_borrowers "$deployment" "$project"

    stop_provider_and_require_stable_stop \
        "$deployment" "$project" "$composition_snapshot"

    repair_temporary_volumes "$deployment" "$project"

    reconcile_selected_runners \
        "$project" "$composition_snapshot" runner_images "$deployment"

    require_frozen_volume_ownership "$deployment" "$project" "$composition_snapshot" \
        'The incumbent provider is stopped or absent; runner startup may have completed.'

    status=0
    run_captured_deployment_compose 3m "$project" "$composition_snapshot" \
        up -d --wait --wait-timeout "$provider_startup_wait_seconds" \
        --remove-orphans --no-deps --no-build --pull never --force-recreate provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider replacement: exact runners were verified, but healthy provider readiness was not confirmed.' \
        'Provider startup may be partial; its current state is uncertain.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment" \
        "Follow logs with: make provider/logs DEPLOYMENT=$deployment"
    require_running_service_image \
        "$project" "$composition_snapshot" provider "$provider_image_id" \
        'Provider startup reported healthy readiness and exact runners were verified; the deployment may already be serving jobs.' \
        "$deployment"
    retire_superseded_api_volumes \
        "$deployment" "$project" "$secret_directory" "$bundle_directory" "$composition_snapshot"
    api_volume_removal_attempted=0
    status=0
    prune_superseded_input_bundles \
        "$secret_directory" "$bundle_directory" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Provider replacement reached healthy readiness, but superseded input generations could not be removed.' \
        'The new provider is serving from its retained input generation.'
)

initialization_started=0
initialization_stage=''

finish_initialization() {
    local status=$? cleanup_status=0
    trap - EXIT
    if [[ -n "$initialization_stage" && \
        ( -e "$initialization_stage" || -L "$initialization_stage" ) ]]; then
        rm -f -- "$initialization_stage" || cleanup_status=$?
        if (( cleanup_status != 0 )); then
            printf 'Warning: could not remove incomplete initialization file: %s\n' \
                "$initialization_stage" >&2
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                status=$cleanup_status
            fi
        fi
    fi
    if (( (status == 130 || status == 143) && initialization_started )); then
        printf '%s\n' \
            'Deployment initialization was interrupted; some initialized paths may remain.' \
            'Rerun the same command to converge safely.' >&2
    elif (( status != 0 && initialization_started )); then
        printf '%s\n' \
            'Deployment initialization did not complete; some initialized paths may remain.' \
            'After correcting the reported problem, rerun the same command to converge safely.' >&2
    fi
    exit "$status"
}

run_initialization_effect() {
    local status=0
    "$@" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    return "$status"
}

create_initialization_stage() {
    local pattern=$1 description=$2 status=0
    initialization_stage="$(mktemp "$pattern")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail "$description"
}

clear_initialization_stage() {
    local stage=$initialization_stage
    [[ -n "$stage" ]] || return 0
    if ! run_initialization_effect rm -f -- "$stage"; then
        fail "cannot remove staged initialization file: $stage"
    fi
    initialization_stage=''
}

publish_config_if_absent() {
    local source=$1 destination=$2 link_status=0
    if [[ -e "$destination" || -L "$destination" ]]; then
        [[ -f "$destination" && ! -L "$destination" ]] ||
            fail "deployment config is not a regular file: $destination"
        return 0
    fi

    create_initialization_stage \
        "${destination%/*}/.${destination##*/}.tmp.XXXXXX" \
        "cannot create a staged deployment config beside: $destination"
    if ! run_initialization_effect \
        install -m 0644 -- "$source" "$initialization_stage"; then
        fail "cannot stage deployment config: $destination"
    fi
    ln -- "$initialization_stage" "$destination" 2>/dev/null || link_status=$?
    if (( link_status == 130 || link_status == 143 )); then
        exit "$link_status"
    fi
    if (( link_status != 0 )); then
        clear_initialization_stage
        [[ -f "$destination" && ! -L "$destination" ]] ||
            fail "cannot publish deployment config: $destination"
        return 0
    fi
    clear_initialization_stage
}

require_controlled_directory() {
    local path=$1 description=$2 control=$3
    [[ -d "$path" && ! -L "$path" ]] ||
        fail "$description is not a regular directory: $path"
    require_controlled_entry "$path" "$description" "$control"
}

preflight_directory() {
    local path=$1 description=$2 control=$3
    [[ -e "$path" || -L "$path" ]] || return 0
    require_controlled_directory "$path" "$description" "$control"
}

ensure_directory() {
    local path=$1 mode=$2 description=$3 control=$4
    if [[ ! -e "$path" && ! -L "$path" ]] &&
        ! run_initialization_effect mkdir --mode="$mode" -- "$path"; then
        [[ -d "$path" && ! -L "$path" ]] ||
            fail "cannot create $description: $path"
    fi
    require_controlled_directory "$path" "$description" "$control"
}

preflight_destination_file() {
    local path=$1 description=$2 control=$3
    [[ ! -e "$path" && ! -L "$path" ]] ||
        {
            [[ -f "$path" && ! -L "$path" ]] ||
                fail "$description is not a regular file: $path"
            require_controlled_entry "$path" "$description" "$control"
        }
}

normalize_file_control() {
    local path=$1 description=$2 permissions status=0
    # Publication may have selected a concurrent winner; validate that final
    # path before deciding whether its mode already satisfies the contract.
    require_controlled_entry "$path" "$description" owner
    permissions="$(stat -Lc '%A' -- "$path")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail "cannot inspect $description permissions: $path"
    if [[ "${permissions:5:1}" != w && "${permissions:8:1}" != w ]]; then
        return 0
    fi
    if ! run_initialization_effect chmod go-w -- "$path"; then
        fail "cannot remove non-owner write access from $description: $path"
    fi
    require_controlled_entry "$path" "$description" owner-write
}

with_implementation_initialization_paths() {
    local key=$1 manifest=$2 callback=$3
    local config_directory=$4 secret_directory=$5
    shift 5
    local binding_config="$config_directory/implementations/$key.toml"
    "$callback" "$key" "${manifest%/*}/$key.toml.example" \
        "$binding_config" "${binding_config%/*}" \
        "${manifest%/*}/secrets" \
        "$secret_directory/implementations/$key" "$@"
}

preflight_implementation_initialization() {
    local key=$1 binding_template=$2 binding_config=$3 implementation_directory=$4
    local example_root=$5 input_root=$6
    require_source_file "$binding_template"
    [[ ! -e "$example_root" && ! -L "$example_root" ]] ||
        require_source_directory "$example_root"
    preflight_directory "$implementation_directory" \
        "deployment implementation $key config path" owner-write
    preflight_directory "$input_root" \
        "deployment implementation $key input path" owner-write
    preflight_destination_file "$binding_config" \
        "implementation $key binding config" owner
}

copy_implementation_secret_examples() {
    local source=$1 destination=$2
    if [[ -e "$source" || -L "$source" ]]; then
        run_initialization_effect \
            cp -a --no-clobber -- "$source/." "$destination/" || return
        run_initialization_effect chmod -R u+rwX,go-rwx -- "$destination"
    fi
}

publish_implementation_initialization() {
    local key=$1 binding_template=$2 binding_config=$3 implementation_directory=$4
    local example_root=$5 input_root=$6
    ensure_directory "$implementation_directory" 0755 \
        "deployment implementation $key config path" owner-write
    ensure_directory "$input_root" 0700 \
        "deployment implementation $key input path" owner-write
    publish_config_if_absent "$binding_template" "$binding_config"
    normalize_file_control "$binding_config" "implementation $key binding config"
    copy_implementation_secret_examples "$example_root" "$input_root"
}

describe_implementation_initialization() {
    local key=$1 _binding_template=$2 binding_config=$3
    local _implementation_directory=$4 example_root=$5 input_root=$6
    printf '  Implementation %s:\n    Edit: %s\n    Private inputs: %s\n    Reviewed examples: %s\n' \
        "$key" "${binding_config#"$repo_root/"}" \
        "${input_root#"$repo_root/"}" "${example_root#"$repo_root/"}"
}

initialize_deployment() {
    local deployment
    resolve_operator_input deployment DEPLOYMENT \
        "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" || exit $?
    validate_deployment_name "$deployment" || exit $?

    local config_example config_template
    require_source_file "$provider_product_deployment"
    read_toml_string config_example "$provider_product_deployment" provider_config_example || return
    [[ "$config_example" != /* && "$config_example" != *..* && -n "$config_example" ]] ||
        fail 'Cannot initialize deployment: provider_config_example must name a repository-relative file without parent traversal.'
    config_template="$repo_root/$config_example"
    require_source_file "$config_template"
    local template_product
    read_toml_string template_product "$config_template" product_id || return
    [[ "$template_product" == "$provider_product_id" ]] ||
        fail 'Cannot initialize deployment: the selected provider config example names a different product. No deployment files were changed.'

    local config_parent="$repo_root/config/deployments"
    local secret_parent="$repo_root/secrets/deployments"
    local config_directory="$config_parent/$deployment"
    local secret_directory="$secret_parent/$deployment"
    local implementation_secret_directory="$secret_directory/implementations"
    local provider_config="$config_directory/provider.toml"
    local deployment_targets="$config_directory/deployment.toml"
    require_source_file "$provider_targets_example"
    require_deployment_targets "$provider_targets_example"

    # Detect every existing path and ownership conflict before the first write.
    preflight_directory "$repo_root/config" 'deployment config root' owner
    preflight_directory "$repo_root/secrets" 'deployment secret root' owner-write
    preflight_directory "$config_parent" 'deployment config parent' owner-write
    preflight_directory "$secret_parent" 'deployment secret parent' owner-write
    preflight_directory "$config_directory" 'deployment config path' owner-write
    preflight_directory "$secret_directory" 'deployment secret path' owner-write
    preflight_directory "$implementation_secret_directory" \
        'deployment implementation secret path' owner-write
    preflight_destination_file "$provider_config" 'deployment config' owner
    preflight_destination_file "$deployment_targets" \
        'deployment target selection' owner
    # Partial initialization must not pair another product's retained config
    # with newly published targets or implementation inputs.
    local existing_product
    if [[ -e "$provider_config" ]]; then
        read_toml_string existing_product "$provider_config" product_id || return
        [[ "$existing_product" == "$provider_product_id" ]] ||
            fail 'Cannot initialize deployment: existing provider.toml selects a different product. No deployment files were changed.'
    fi
    if [[ -e "$deployment_targets" ]]; then
        require_deployment_targets "$deployment_targets" || return
    fi
    visit_provider_implementations with_implementation_initialization_paths \
        preflight_implementation_initialization "$config_directory" "$secret_directory"

    initialization_started=1
    trap finish_initialization EXIT
    ensure_directory "$repo_root/secrets" 0700 'deployment secret root' owner-write
    ensure_directory "$config_parent" 0700 'deployment config parent' owner-write
    ensure_directory "$secret_parent" 0700 'deployment secret parent' owner-write
    ensure_directory "$config_directory" 0755 'deployment config path' owner-write
    ensure_directory "$secret_directory" 0700 'deployment secret path' owner-write
    ensure_directory "$implementation_secret_directory" 0700 \
        'deployment implementation secret path' owner-write
    publish_config_if_absent "$config_template" "$provider_config"
    normalize_file_control "$provider_config" 'deployment config'
    publish_config_if_absent "$provider_targets_example" "$deployment_targets"
    normalize_file_control "$deployment_targets" 'deployment target selection'
    visit_provider_implementations with_implementation_initialization_paths \
        publish_implementation_initialization "$config_directory" "$secret_directory"
    initialization_started=0
    trap - EXIT
    printf '%s\n' \
        "Deployment initialized: $deployment" \
        "  Edit: config/deployments/$deployment/provider.toml" \
        "  Select targets: config/deployments/$deployment/deployment.toml"
    visit_provider_implementations with_implementation_initialization_paths \
        describe_implementation_initialization "$config_directory" "$secret_directory"
    printf '%s\n' \
        "  Create private API settings: secrets/deployments/$deployment/api.toml (see README)" \
        '  Set delivery.project and delivery.socket_group_id in provider.toml to select shared socket grants.'
}

resolve_observed_deployment() {
    local -n resolved_deployment=$1
    local selected
    if [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" == 'command line' ]]; then
        resolve_operator_input selected DEPLOYMENT \
            "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" || exit $?
        validate_deployment_name "$selected" || exit $?
        resolved_deployment=$selected
        return 0
    fi

    local inventory
    inventory="$(list_initialized_deployments "$repo_root")"
    local -a choices=()
    [[ -z "$inventory" ]] || mapfile -t choices <<< "$inventory"
    if [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" != 'command line' && \
        ${#choices[@]} -eq 0 ]]; then
        fail \
            'No initialized provider deployment is available for interactive selection.' \
            'Supply DEPLOYMENT=<name> to operate on retained runtime state whose config marker is missing.'
    fi
    resolve_operator_input selected DEPLOYMENT \
        "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" \
        "${choices[@]}" || exit $?
    validate_deployment_name "$selected" || exit $?
    resolved_deployment=$selected
}

run_deployment_down() {
    local deployment
    resolve_observed_deployment deployment
    require_source_file "$provider_teardown_compose"
    local project="$deployment_project_prefix-$deployment"
    acquire_runtime_lock "$project" \
        "provider deployment operation for DEPLOYMENT=$deployment"

    local snapshot status=0
    snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --format '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.State}}'
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin provider teardown: Docker could not inspect deployment project $project. No container was intentionally changed."

    local row container_id service observed_project checkout
    local observed_deployment oneoff observed_state extra
    local -a provider_ids=() provider_states=()
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r container_id service observed_project checkout \
            observed_deployment oneoff observed_state extra <<< "$row"
        [[ "$container_id" =~ ^[0-9a-f]{64}$ && \
            "$service" =~ ^[a-z0-9][a-z0-9_.-]*$ && \
            "$observed_project" == "$project" && \
            "$checkout" == "$repo_root" && \
            "$observed_deployment" == "$deployment" && \
            ( "$oneoff" == True || "$oneoff" == False ) && \
            "$observed_state" =~ ^(created|exited|restarting|running|dead|paused|removing)$ && \
            -z "${extra:-}" ]] || fail \
                "Cannot begin provider teardown: project $project contains a container whose ownership record is foreign or malformed." \
                'No container was intentionally changed.'
        if [[ "$service" == provider ]]; then
            provider_ids+=("$container_id")
            provider_states+=("$observed_state")
        fi
        # Teardown accepts broken but owned topology. In particular, an old
        # one-off or retired service must not make the recovery operation
        # depend on the runner definition that originally created it.
        # Compose stop excludes one-offs. Their label does not prove absence
        # of reporting duties, so a live provider one-off must block removal.
    done <<< "$snapshot"

    status=0
    run_teardown_compose "$project" \
        stop --timeout -1 provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider teardown: provider stop was not confirmed; terminal-delivery state is uncertain and the provider may still be draining.' \
        'No runner teardown, container removal or network removal was requested. Docker may already be stopping the provider and may keep waiting after this command ends; this request will not force-kill the provider.' \
        'Provider and runner states remain unconfirmed; inspect both before retrying.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    local index
    for index in "${!provider_ids[@]}"; do
        require_stable_provider_stop "$deployment" "${provider_ids[$index]}" \
            "${provider_states[$index]}" 'provider teardown'
    done

    status=0
    run_teardown_compose "$project" \
        down --timeout "$provider_stop_grace_seconds" --remove-orphans || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider teardown: provider stop was confirmed, but container and network removal may be partial.' \
        'The teardown did not request removal of retained provider or runner volumes.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    printf '%s\n' \
        "Provider deployment stopped: DEPLOYMENT=$deployment" \
        'Containers and the project network were removed.' \
        'No volume removal was requested; any retained deployment volumes remain.'
}

retain_status_runner() {
    local key=$1 _manifest=$2 _runner=$3 counts_name=$4 service
    local -n counts=$counts_name
    implementation_runner_service service "$key"
    counts[$service]=0
}

is_owned_api_route_container() {
    local container=$1 project=$2 deployment=$3 service=$4 receipt status=0 route role binding owner snapshot image extra bundle expected
    receipt="$(run_bounded 60s docker inspect --format $'{{index .Config.Labels "org.nmr-provider-tools.route"}}\t{{index .Config.Labels "org.nmr-provider-tools.route-role"}}\t{{index .Config.Labels "org.nmr-provider-tools.binding"}}\t{{index .Config.Labels "io.magnet.deployment"}}\t{{index .Config.Labels "com.docker.compose.project.config_files"}}\t{{.Image}}' "$container")" || status=$?
    (( status != 130 && status != 143 )) || return "$status"
    (( status == 0 )) || return 3
    IFS=$'\t' read -r route role binding owner snapshot image extra <<< "$receipt"
    [[ "$route" == "$project" && ( "$role" == proxy || "$role" == initializer ) && \
        -n "$binding" && "$owner" == "$deployment" && -z "${extra:-}" && \
        "$snapshot" == */compose.yml && "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    bundle=${snapshot%/compose.yml}
    [[ "${bundle%/*}" == "$repo_root/secrets/deployments/$deployment/bundles" && \
        "${bundle##*/}" == generation-* ]] || return 1
    [[ -d "$bundle" && ! -L "$bundle" && -f "$snapshot" && ! -L "$snapshot" ]] || return 3
    status=0
    expected="$(api_route_service "$project" "$snapshot" "$deployment" "$image" "$role" "$binding")" || status=$?
    (( status != 130 && status != 143 )) || return "$status"
    (( status == 0 )) || return 3
    [[ "$expected" == "$service" ]]
}

run_deployment_status() {
    local deployment
    resolve_observed_deployment deployment
    load_deployment_product_declaration "$deployment" || return
    local project="$deployment_project_prefix-$deployment"
    local -A runner_counts=()
    visit_runner_backed_implementations retain_status_runner \
        runner_counts || return
    local container_snapshot container_status=0
    container_snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --format 'service={{.Label "com.docker.compose.service"}}	oneoff={{.Label "com.docker.compose.oneoff"}}	deployment={{.Label "io.magnet.deployment"}}	id={{.ID}}	image={{.Image}}	inputs={{.Label "io.magnet.image.input-id"}}	revision={{.Label "org.opencontainers.image.revision"}}	target={{.Label "io.magnet.runner.target"}}	state={{.State}}	status={{.Status}}	checkout={{.Label "com.docker.compose.project.working_dir"}}'
    )" || container_status=$?
    (( container_status == 0 )) || exit_external_failure "$container_status" \
        "Cannot complete provider status: Docker could not inspect deployment project $project."

    local running_provider_id=''
    local provider_count=0 oneoff_count=0
    local row service service_field oneoff_field deployment_field id_field image_field route_status
    local inputs_field revision_field target_field state_field status_field
    local checkout_field extra field
    local -a container_rows=()
    if [[ -n "$container_snapshot" ]]; then
        while IFS= read -r row; do
            IFS=$'\t' read -r service_field oneoff_field deployment_field \
                id_field image_field inputs_field revision_field target_field \
                state_field status_field checkout_field extra <<< "$row"
            [[ "$service_field" == service=?* && \
                ( "$oneoff_field" == oneoff=True || "$oneoff_field" == oneoff=False ) && \
                "$deployment_field" == "deployment=$deployment" && \
                "$id_field" =~ ^id=[0-9a-f]{64}$ && \
                "$image_field" == image=?* && \
                "$inputs_field" == inputs=* && \
                "$revision_field" == revision=* && \
                "$target_field" == target=* && \
                "$state_field" == state=?* && \
                "$status_field" == status=?* && \
                "$checkout_field" == "checkout=$repo_root" && \
                -z "${extra:-}" ]] ||
                fail "Cannot complete provider status: Docker returned an unrecognized container record for $project."
            for field in "$service_field" "$oneoff_field" "$deployment_field" \
                "$image_field" "$inputs_field" "$revision_field" \
                "$target_field" "$state_field" "$status_field" "$checkout_field"; do
                [[ "$field" != *[[:cntrl:]]* ]] ||
                    fail "Cannot complete provider status: Docker returned an unsafe container record for $project."
            done
            service=${service_field#service=}
            if [[ "$service" != provider && -z "${runner_counts[$service]+declared}" ]]; then
                if [[ ( "$service" == api || "$service" == api-init ) && "$oneoff_field" == oneoff=False ]]; then
                    if is_owned_api_route_container "${id_field#id=}" "$project" "$deployment" "$service"; then
                        :
                    else
                        route_status=$?
                        (( route_status != 130 && route_status != 143 )) || exit "$route_status"
                        if (( route_status == 3 )); then
                            fail 'Cannot complete provider status: the captured API route or its deployment snapshot is unavailable or changed. Retry, or wait for any deployment operation to finish.'
                        fi
                        fail "Cannot complete provider status: project $project contains an unknown service."
                    fi
                else
                    fail "Cannot complete provider status: project $project contains an unknown service."
                fi
                container_rows+=("$row")
                continue
            fi
            container_rows+=("$row")
            if [[ "$oneoff_field" == oneoff=True ]]; then
                ((oneoff_count += 1))
                continue
            fi
            case "$service_field" in
                service=provider)
                    ((provider_count += 1))
                    (( provider_count <= 1 )) ||
                        fail "Cannot complete provider status: project $project has multiple provider containers."
                    [[ "$state_field" != state=running ]] ||
                        running_provider_id=${id_field#id=}
                    ;;
                *)
                    ((runner_counts[$service] += 1))
                    (( runner_counts[$service] <= 1 )) || fail \
                        "Cannot complete provider status: project $project has multiple containers for runner service $service."
                    ;;
            esac
        done <<< "$container_snapshot"
    fi

    local volume_snapshot volume_status=0 volume_row volume_name
    local volume_project volume_deployment volume_extra
    local -a volume_rows=()
    volume_snapshot="$(
        run_bounded 60s docker volume ls \
            --filter "label=com.docker.compose.project=$project" \
            --format '{{.Name}}	{{.Label "com.docker.compose.project"}}	{{.Label "io.magnet.deployment"}}'
    )" || volume_status=$?
    (( volume_status == 0 )) || exit_external_failure "$volume_status" \
        "Cannot complete provider status: Docker could not inspect retained volumes for $project."
    while IFS= read -r volume_row; do
        [[ -n "$volume_row" ]] || continue
        IFS=$'\t' read -r volume_name volume_project volume_deployment \
            volume_extra <<< "$volume_row"
        [[ "$volume_name" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ && \
            "$volume_project" == "$project" && \
            "$volume_deployment" == "$deployment" && \
            -z "${volume_extra:-}" ]] ||
            fail "Cannot complete provider status: Docker returned an unrecognized volume record for $project."
        volume_rows+=("volume=$volume_name"$'\t'"deployment=$volume_deployment")
    done <<< "$volume_snapshot"

    local lifecycle_record lifecycle_status=0
    if [[ -z "$running_provider_id" ]]; then
        lifecycle_record='provider lifecycle record unavailable: no running durable provider container'
    else
        lifecycle_record="$(
            run_bounded 30s docker exec "$running_provider_id" \
                magnet-provider-product status
        )" || lifecycle_status=$?
        if (( lifecycle_status == 130 || lifecycle_status == 143 )); then
            exit "$lifecycle_status"
        fi
        if (( lifecycle_status != 0 )); then
            lifecycle_record='provider lifecycle record unavailable: the captured running provider no longer yielded its record'
        elif [[ ! "$lifecycle_record" =~ ^[a-z][a-z0-9_:]*$ ]]; then
            fail 'Cannot complete provider status: the running provider returned an unrecognized lifecycle record.'
        fi
    fi

    ((${#container_rows[@]} == 0)) || printf '%s\n' "${container_rows[@]}"
    (( oneoff_count == 0 )) || printf \
        'provider lifecycle note: %d Compose one-off container record(s) shown above; excluded from durable service state\n' \
        "$oneoff_count"
    ((${#volume_rows[@]} == 0)) || printf '%s\n' "${volume_rows[@]}"
    printf '%s\n' "$lifecycle_record"
}

suggest_log_candidates() {
    local role=$1 service=$2 implementation=${3:-} snapshot status=0
    snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.service=$service" \
            --filter 'label=com.docker.compose.oneoff=False' \
            --format '{{.ID}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}'
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    if (( status != 0 )); then
        printf 'Potential %s containers unavailable: Docker inspection failed.\n' \
            "$role" >&2
        return 0
    fi

    local row container_id state project checkout candidate_deployment extra
    local -a candidates=()
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r container_id state project checkout \
            candidate_deployment extra <<< "$row"
        [[ "$container_id" =~ ^[0-9a-f]{64}$ && \
            "$state" =~ ^[a-z]+$ && \
            "$candidate_deployment" =~ ^[a-z0-9][a-z0-9_-]*$ && \
            "$project" == "$deployment_project_prefix-$candidate_deployment" && \
            "$checkout" == "$repo_root" && -z "${extra:-}" ]] || continue
        candidates+=("$candidate_deployment"$'\t'"$state"$'\t'"$container_id")
    done <<< "$snapshot"

    if ((${#candidates[@]} == 0)); then
        printf 'Potential %s containers: none found for this checkout.\n' \
            "$role" >&2
        return 0
    fi
    printf 'Potential %s containers:\n' "$role" >&2
    local candidate
    for candidate in "${candidates[@]}"; do
        IFS=$'\t' read -r candidate_deployment state container_id <<< "$candidate"
        printf '  DEPLOYMENT=%s state=%s container=%s\n' \
            "$candidate_deployment" "$state" "${container_id:0:12}" >&2
        if [[ "$role" == runner ]]; then
            printf '    make runner/logs DEPLOYMENT=%s IMPLEMENTATION=%s\n' \
                "$candidate_deployment" "$implementation" >&2
        else
            printf '    make provider/logs DEPLOYMENT=%s\n' \
                "$candidate_deployment" >&2
        fi
    done
}

follow_deployment_logs() {
    local role=$1 service=$2 implementation=${3:-} deployment=${4:-}
    [[ "$role" == provider || "$role" == runner ]] ||
        fail "unknown provider deployment log role: $role"
    [[ -n "$deployment" ]] || resolve_observed_deployment deployment
    local project="$deployment_project_prefix-$deployment"
    local snapshot status=0
    snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --filter "label=com.docker.compose.service=$service" \
            --filter "label=io.magnet.deployment=$deployment" \
            --filter 'label=com.docker.compose.oneoff=False' \
            --format '{{.ID}}\t{{.Label "com.docker.compose.project.working_dir"}}'
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot show $role logs: Docker could not inspect deployment project $project."

    local -a records=()
    [[ -z "$snapshot" ]] || mapfile -t records <<< "$snapshot"
    if ((${#records[@]} != 1)); then
        if ((${#records[@]} == 0)); then
            printf 'Cannot show %s logs: project %s has no %s container.\n' \
                "$role" "$project" "$role" >&2
        else
            printf 'Cannot show %s logs: project %s does not identify exactly one %s container.\n' \
                "$role" "$project" "$role" >&2
        fi
        suggest_log_candidates "$role" "$service" "$implementation"
        return 2
    fi

    local container_id checkout extra
    IFS=$'\t' read -r container_id checkout extra <<< "${records[0]}"
    [[ "$container_id" =~ ^[0-9a-f]{64}$ && -n "$checkout" && \
        -z "${extra:-}" ]] ||
        fail "Cannot show $role logs: Docker returned an unrecognized log-container record."
    [[ "$checkout" == "$repo_root" ]] ||
        fail "Cannot show $role logs: the selected container does not belong to this checkout."

    printf 'Following %s logs: DEPLOYMENT=%s container=%s\n' \
        "$role" "$deployment" "${container_id:0:12}" >&2
    if [[ "$role" == provider ]]; then
        printf '%s\n' \
            'Provider INFO logging is event-driven; healthy idle polling is intentionally silent.' \
            'No following lines means this container has no retained or new provider events.' >&2
    fi
    printf '%s\n' 'Press Ctrl-C to stop following.' >&2
    exec docker logs --follow --timestamps --tail 200 "$container_id"
}

append_runner_implementation_choice() {
    local key=$1 _manifest=$2 _runner=$3 choices_name=$4
    local -n choice_output=$choices_name
    choice_output+=("$key")
}

follow_runner_logs() {
    local deployment
    resolve_observed_deployment deployment
    load_deployment_product_declaration "$deployment" || return
    local -a choices=()
    visit_runner_backed_implementations append_runner_implementation_choice \
        choices || return
    ((${#choices[@]} > 0)) || fail \
        'Cannot show runner logs: the selected product declares no runner-backed implementation.'
    local implementation service choice selected=0
    resolve_operator_input implementation IMPLEMENTATION \
        "${IMPLEMENTATION_INPUT_ORIGIN:-}" "${IMPLEMENTATION_INPUT:-}" \
        "${choices[@]}" || return
    for choice in "${choices[@]}"; do
        [[ "$implementation" != "$choice" ]] || selected=1
    done
    (( selected == 1 )) ||
        fail 'IMPLEMENTATION must select one runner-backed provider implementation'
    implementation_runner_service service "$implementation"
    follow_deployment_logs runner "$service" "$implementation" "$deployment"
}

list_deployments() {
    local inventory name
    inventory="$(list_initialized_deployments "$repo_root")"
    if [[ -z "$inventory" ]]; then
        printf '%s\n' 'No initialized provider deployments.'
        return 0
    fi
    while IFS= read -r name; do
        printf 'DEPLOYMENT=%s\n' "$name"
    done <<< "$inventory"
}

case "$action" in
    provider-build) load_provider_product_declaration ;;
    provider-check|provider-interpreter-outage-check|provider-g01-recovery-check|provider-g01-start-replay-check)
        load_provider_product_proof
        ;;
    init) load_provider_product_declaration ;;
esac

case "$action" in
    config) (hold_image_operation_lock "$repo_root"; render_deployment_config) ;;
    down) run_deployment_down ;;
    init) initialize_deployment ;;
    list) list_deployments ;;
    provider-build) (build_provider_image); retire_images_after_build "$repo_root" ;;
    provider-check) (hold_image_operation_lock "$repo_root"; run_provider_check nominal) ;;
    provider-g01-recovery-check) (hold_image_operation_lock "$repo_root"; run_provider_check g01-recovery) ;;
    provider-g01-start-replay-check) (hold_image_operation_lock "$repo_root"; run_provider_check g01-start-replay) ;;
    provider-interpreter-outage-check) \
        (hold_image_operation_lock "$repo_root"; run_provider_check interpreter-outage) ;;
    provider-logs) follow_deployment_logs provider provider ;;
    runner-build) (build_runner_image); retire_images_after_build "$repo_root" ;;
    runner-check|runner-memory-check) hold_image_operation_lock "$repo_root"; run_runner_check ;;
    runner-logs) follow_runner_logs ;;
    status) run_deployment_status ;;
    image-retire)
        require_source_file "$repo_root/scripts/retire-images.py"
        python3 -B -P "$repo_root/scripts/retire-images.py"
        ;;
    up)
        run_deployment_up
        # Its subshell has released shared image and deployment/secret locks.
        if image_operation_handoff_active "$repo_root"; then :
        elif python3 -B -P "$repo_root/scripts/retire-images.py"; then :; else
            printf '%s\n' 'Provider deployment is ready; obsolete-image retirement is incomplete. Retry make packages/images/retire without redeploying.' >&2
        fi
        ;;
esac
