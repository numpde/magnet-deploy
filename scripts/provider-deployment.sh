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

if [[ -n "${READER_PRODUCT_INPUT_ORIGIN:-}" && "${READER_PRODUCT_INPUT_ORIGIN}" != undefined ]]; then
    [[ "$action" == journal-inspect ]] || fail \
        'Cannot use READER_PRODUCT: it is accepted only by provider/deployment/journal/inspect, not archival or deployment changes.'
    [[ "${READER_PRODUCT_INPUT_ORIGIN}" == 'command line' ]] || fail \
        'Cannot select the journal reader from ambient or file-based configuration: supply READER_PRODUCT explicitly on the make command line.'
fi

# Product selection initializes a deployment or selects a build/proof package;
# product-dependent named operations read their persisted targets instead.
# Refuse ambient selection and wrong actions before source or engine effects.
provider_product_selection=default
if [[ "$action" == provider-g01-recovery-check || "$action" == provider-g01-terminal-replay-check || "$action" == provider-g01-start-replay-check ]]; then
    provider_product_selection=g01_local
fi
if [[ -n "${PRODUCT_INPUT_ORIGIN:-}" && "${PRODUCT_INPUT_ORIGIN}" != undefined ]]; then
    [[ "$action" == provider-build || "$action" == provider-check || "$action" == init ]] || fail \
        'Cannot use PRODUCT: select provider/image/build, provider/test/runtime or provider/deployment/init. Existing deployment operations use the saved product_id.'
    [[ "${PRODUCT_INPUT_ORIGIN}" == 'command line' ]] || fail \
        'Cannot select the provider product from ambient or file-based configuration: supply PRODUCT explicitly on the make command line.'
    case "${PRODUCT_INPUT:-}" in
        default|g01_local) provider_product_selection=$PRODUCT_INPUT ;;
        *) fail 'Cannot select a provider product: PRODUCT must be default or g01_local. No input capture or Docker operation was started.' ;;
    esac
fi
readonly provider_product_selection

if [[ -n "${IMAGE_BUILD_INTERFACE_INPUT_ORIGIN:-}" && "${IMAGE_BUILD_INTERFACE_INPUT_ORIGIN}" != undefined ]]; then
    [[ "$action" == provider-build || "$action" == runner-build ]] || fail \
        'Cannot use IMAGE_BUILD_INTERFACE: select provider/image/build or runner/image/build.'
    [[ "${IMAGE_BUILD_INTERFACE_INPUT_ORIGIN}" == 'command line' ]] || fail \
        'Cannot use IMAGE_BUILD_INTERFACE from ambient or file-based configuration: supply it explicitly on the make command line.'
    [[ "${IMAGE_BUILD_INTERFACE_INPUT:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$ ]] || fail \
        'Cannot begin the image build: set IMAGE_BUILD_INTERFACE=system for normal routing, or name one interface using 1-15 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit. No build was started.'
fi

# Build transport is opt-in on Make's literal command line, never ambient
# configuration. Reject wrong origins/actions before selector or Docker effects.
validate_runner_build_input() {
    local name=$1 origin=$2 value=$3
    [[ -n "$origin" && "$origin" != undefined ]] || return 0
    [[ "$action" == runner-build ]] || fail \
        "Cannot use $name: it is accepted only by make runner/image/build for G01."
    [[ "$origin" == 'command line' ]] || fail \
        "Cannot use $name from ambient or file-based configuration: supply it explicitly on the make command line."
    [[ -n "$value" ]] || fail \
        "Cannot begin runner image build: $name was supplied empty; omit it to use the normal default."
    if [[ "$name" == RUNNER_BUILD_NETWORK ]]; then
        [[ "$value" == default || "$value" == none ]] || fail \
            'Cannot begin runner image build: RUNNER_BUILD_NETWORK must be default or none.'
    fi
}

validate_runner_build_input RUNNER_WHEELHOUSE \
    "${RUNNER_WHEELHOUSE_INPUT_ORIGIN:-}" "${RUNNER_WHEELHOUSE_INPUT:-}"
validate_runner_build_input RUNNER_BUILD_NETWORK \
    "${RUNNER_BUILD_NETWORK_INPUT_ORIGIN:-}" "${RUNNER_BUILD_NETWORK_INPUT:-}"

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
    reject_command_line_input LOCALHOST_CA_CERTIFICATE \
        "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}"
}

reject_deployment_and_runner_inputs() {
    reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
    reject_non_deployment_inputs
}

case "$action" in
    init|status|provider-logs|runner-logs|down|journal-inspect|journal-archive-closed) reject_non_deployment_inputs ;;
    list|provider-build) reject_deployment_and_runner_inputs ;;
    runner-build)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
        reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
        reject_command_line_input LOCALHOST_CA_CERTIFICATE \
            "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}"
        ;;
    runner-check)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
        reject_command_line_input LOCALHOST_CA_CERTIFICATE \
            "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}"
        ;;
    provider-check|provider-interpreter-outage-check|provider-g01-recovery-check|provider-g01-terminal-replay-check|provider-g01-start-replay-check) \
        reject_deployment_and_runner_inputs ;;
    config|up)
        reject_command_line_input RUNNER "${RUNNER_INPUT_ORIGIN:-}"
        reject_command_line_input TARGET "${TARGET_INPUT_ORIGIN:-}"
        reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
        [[ "${PROVIDER_LOCALHOST:-0}" == 0 || \
            "${PROVIDER_LOCALHOST:-0}" == 1 ]] ||
            fail 'PROVIDER_LOCALHOST must be supplied by make as 0 or 1'
        if [[ "${PROVIDER_LOCALHOST:-0}" == 1 ]]; then
            [[ "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" == \
                'command line' ]] ||
                fail 'LOCALHOST_CA_CERTIFICATE must be set on the make command line for a localhost deployment operation'
        elif [[ "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" == \
            'command line' ]]; then
            fail \
                'LOCALHOST_CA_CERTIFICATE is accepted only by provider/deployment/config/localhost or provider/deployment/up/localhost'
        fi
        ;;
    *) fail "unknown repository operation: $action" ;;
esac

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly deployment_project_prefix=magnet-deploy-provider
readonly provider_stop_grace_seconds=600
readonly operator_uid="$(id -u)"
[[ "$operator_uid" =~ ^(0|[1-9][0-9]*)$ ]] ||
    fail 'operator UID must be a non-negative integer'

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

readonly product_admission="$repo_root/scripts/provider-product-admission.sh"
require_source_file "$product_admission"
# shellcheck source=scripts/provider-product-admission.sh
source "$product_admission"

readonly provider_teardown_compose="$repo_root/compose/provider-teardown.yml"
readonly provider_compose="$repo_root/compose/provider.yml"
readonly provider_deployment_compose="$repo_root/compose/provider-deployment.yml"
readonly provider_localhost_compose="$repo_root/compose/provider-localhost.yml"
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
    install -m 0600 -- "$source" "$destination" || return
    provider_input_apply_file_acl "$destination"
}

freeze_provider_input_directory() (
    local source=$1 destination=$2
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
                "$entry" "$destination/${entry##*/}" || return
        else
            fail "provider input tree contains an unsupported entry: $entry"
        fi
    done
    provider_input_apply_directory_acl "$destination"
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

cleanup_image_build_context() {
    local primary_status=$? cleanup_status=0
    trap - EXIT
    if [[ -n "$image_build_context" && \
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

# Use the existing terminal/explicit-input choice before capture or build
# effects. Interface names come from this host, not a shared routing default.
resolve_image_build_interface() {
    local -n interface_output=$1
    local -a choices=(system)
    local path name
    for path in /sys/class/net/*; do
        [[ -e "$path" ]] || continue
        name=${path##*/}
        [[ "$name" == system || "$name" == lo ]] || choices+=("$name")
    done
    resolve_operator_input interface_output IMAGE_BUILD_INTERFACE \
        "${IMAGE_BUILD_INTERFACE_INPUT_ORIGIN:-undefined}" "${IMAGE_BUILD_INTERFACE_INPUT:-}" "${choices[@]}" || return
    [[ "$interface_output" == system || \
        ( "$interface_output" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$ && -e "/sys/class/net/$interface_output" ) ]] || {
        operator_input_error 'Cannot begin the image build: choose system routing or an available network interface. No build was started.'
        return
    }
}

# An already-admitted Git revision crosses this boundary only as a verified
# local image identity. Private capture state is removed before success is
# reported; failures preserve whether Docker may have changed the local tag.
build_captured_image() {
    [[ $# -ge 3 ]] || fail 'captured image build received incomplete inputs'
    local component=$1 revision=$2 image_platform=$3
    shift 3
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
        fail 'captured image build received a malformed Git revision'
    local build_interface
    resolve_image_build_interface build_interface || exit $?

    local deadline dockerfile rerun runner='' target=''
    local provider_contract_inventory=''
    local runner_ref='' runner_contract=''
    local -a materialize_arguments=(
        "$component" "$revision" "$image_platform"
    )
    local -a reference_arguments resolver_arguments
    local -a component_build_arguments=()
    local -a transport_build_arguments=()
    local -a pull_arguments=(--pull)
    local wheelhouse_digest='' build_network=default
    case "$component" in
        provider)
            [[ $# -eq 0 ]] || fail \
                'provider captured image build accepts no component coordinates'
            deadline=10m
            dockerfile=containers/provider/Dockerfile
            rerun="Rerun: make provider/image/build PRODUCT=$provider_product_selection IMAGE_BUILD_INTERFACE=$build_interface"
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
            rerun="Rerun: make runner/image/build RUNNER=$runner TARGET=$target"
            materialize_arguments+=("$runner" "$target")
            if [[ "$runner" == g_01_nmr_forward ]]; then
                build_network=${RUNNER_BUILD_NETWORK_INPUT:-default}
                if [[ -n "${RUNNER_WHEELHOUSE_INPUT:-}" || "$build_network" == none ]]; then
                    rerun='Repeat the original command with the same wheelhouse and build-network selections.'
                fi
            fi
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

    local primary_context=$image_build_context
    if [[ "$runner" == g_01_nmr_forward ]]; then
        primary_context="$image_build_context/committed"
        mkdir -m 0700 -- "$primary_context" || exit_external_failure "$?" \
            'Cannot begin runner image build: the committed-input directory could not be created. No Docker image build was started.'
        local wheelhouse_capture="$repo_root/scripts/runner-wheelhouse.py"
        require_source_file "$wheelhouse_capture"
        status=0
        # The copy has no children. A process-group deadline waits for actual
        # termination before the EXIT cleanup removes the outer envelope.
        wheelhouse_digest="$(
            timeout --signal=TERM --kill-after=30s -- 5m \
                python3 -P -B "$wheelhouse_capture" \
                "${RUNNER_WHEELHOUSE_INPUT:-}" "$image_build_context"
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot begin runner image build: wheel capture did not complete successfully (status $status; outer deadline five minutes). No Docker image build was started."
        [[ "$wheelhouse_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
            'Cannot begin runner image build: wheel capture returned a malformed transport digest. No Docker image build was started.'
        transport_build_arguments=(
            --build-context "runner_wheelhouse=$image_build_context/wheelhouse"
            --build-arg "RUNNER_BUILD_NETWORK=$build_network"
            --label "io.magnet.runner.wheelhouse-digest.v1=$wheelhouse_digest"
            --label "io.magnet.runner.build-network=$build_network"
        )
        if [[ "$build_network" == none ]]; then
            pull_arguments=(--pull=false)
            transport_build_arguments+=(--network none)
        fi
    fi

    local input_id
    status=0
    input_id="$(
        "$image_build_inputs" materialize \
            "${materialize_arguments[@]}" "$primary_context"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin $component image build: committed $component inputs could not be captured. No Docker image build was started."
    [[ "$input_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        "Cannot begin $component image build: input capture returned a malformed identity. No Docker image build was started."
    if [[ "$component" == runner ]]; then
        read_runner_identity runner_ref runner_contract \
            "$primary_context" "$runner"
        [[ "$runner_ref" == "$runner" ]] ||
            fail "Cannot begin runner image build: captured identity selects $runner_ref instead of $runner. No Docker image build was started."
        component_build_arguments=(
            --build-arg "RUNNER_REF=$runner_ref"
            --build-arg "RUNNER_CONTRACT_ID=$runner_contract"
            --build-arg "RUNNER_TARGET=$target"
        )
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
        "${pull_arguments[@]}" --platform "$image_platform"
        "${transport_build_arguments[@]}" "${component_build_arguments[@]}"
        --build-arg "SOURCE_REVISION=$revision" --build-arg "IMAGE_INPUT_ID=$input_id"
        --file "$primary_context/$dockerfile" --tag "$image_reference" "$primary_context"
    )
    local selected_operation='' exported_image_id=''
    status=0
    if [[ "$build_interface" != system ]]; then
        local selected_builder="$repo_root/scripts/selected-image-build.py"
        require_source_file "$selected_builder"
        # prepare cannot launch a service. Until it returns, this caller still
        # owns capture cleanup; afterward the operation owns it through join.
        selected_operation="$(python3 -I -B "$selected_builder" prepare \
            --checkout "$repo_root" --capture "$image_build_context" \
            --interface "$build_interface" --deadline "$deadline" \
            -- "${captured_build_arguments[@]}")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot prepare the interface-selected image build. No build service was launched.'
        [[ "$selected_operation" == "$repo_root/state/image-builds/operation."* && \
            "${selected_operation##*/}" =~ ^operation\.[0-9a-f]{32}$ ]] || fail \
            'Cannot admit the prepared build operation: its owned path is invalid. No build service was launched.'
        image_build_context=''
        # Only Docker is wrapped; ordinary shell utilities retain their PATH.
        # The wrapper itself execs Docker in the frozen credential-free env.
        export PATH="$selected_operation/caller-bin:$PATH"
        exported_image_id="$(python3 -I -B "$selected_operation/helper.py" launch "$selected_operation")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete the selected $component image build. Operation and captured inputs remain at $selected_operation; no image success was reported."
        [[ "$exported_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
            'Cannot admit the selected image build: its exporter identity is invalid. Operation files and captured inputs remain.'
    else
        run_bounded "$deadline" docker build "${captured_build_arguments[@]}" || status=$?
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete $component image build: Docker did not finish successfully within outer deadline $deadline for $image_reference." \
        'The inputs-tagged image or build cache may exist locally, but its final identity was not verified.' \
        "$rerun"

    local image_id
    resolver_arguments=("$component" "$image_reference" "$input_id")
    if [[ "$component" == runner ]]; then
        resolver_arguments+=("$runner_ref" "$runner_contract" "$target")
    fi
    status=0
    image_id="$(
        "$image_identity_resolver" "${resolver_arguments[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot confirm the completed $component image build: Docker reported success, but the content-selected tag did not yield its expected identity." \
        "The local tag may have changed: $image_reference"
    [[ -z "$exported_image_id" || "$image_id" == "$exported_image_id" ]] || fail \
        'Cannot admit the selected image: the existing tag resolver returned a different immutable ID from the exporter. The tag may have changed; operation files and captured inputs remain.'
    if [[ "$component" == provider ]]; then
        require_provider_contract_inventory \
            "$image_id" "$provider_contract_inventory"
    fi
    if [[ "$runner" == g_01_nmr_forward ]]; then
        local observed_transport
        status=0
        observed_transport="$(
            run_bounded 60s docker image inspect --format \
                '{{index .Config.Labels "io.magnet.runner.wheelhouse-digest.v1"}}|{{index .Config.Labels "io.magnet.runner.build-network"}}__end__' \
                "$image_id"
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot confirm runner build provenance: Docker could not inspect the admitted immutable image. The local tag or build cache may have changed.'
        [[ "$observed_transport" == "$wheelhouse_digest|${build_network}__end__" ]] || fail \
            'Cannot confirm runner build provenance: the admitted image does not record the supplied wheel snapshot and build-step network mode. The local tag or build cache may have changed.'
    fi

    local completed_context=$image_build_context
    image_build_context=''
    trap - EXIT
    status=0
    if [[ -n "$selected_operation" ]]; then
        completed_context=$selected_operation
        python3 -I -B "$selected_operation/helper.py" finish "$selected_operation" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            "The $component image was built and verified, but disposal of the selected operation did not finish: $selected_operation. The helper diagnostic identifies the disposal phase; no rebuild is required."
    else
        rm -rf -- "$completed_context" || status=$?
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "The $component image was built and verified, but its captured build context could not be removed and may remain: $completed_context"
    printf 'built and verified %s image=%s revision=%s inputs=%s\n' \
        "$image_reference" "$image_id" "$revision" "$input_id"
    if [[ "$runner" == g_01_nmr_forward ]]; then
        printf 'runner build transport wheels=%s build-step-network=%s\n' \
            "$wheelhouse_digest" "$build_network"
    fi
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
    if [[ "$runner" != g_01_nmr_forward && \
        ( "${RUNNER_WHEELHOUSE_INPUT_ORIGIN:-}" == 'command line' || \
          "${RUNNER_BUILD_NETWORK_INPUT_ORIGIN:-}" == 'command line' ) ]]; then
        fail 'Cannot begin runner image build: wheelhouse and build-network inputs are supported only for G01. No runner input proof or Docker image build was started.'
    fi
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

exit_interrupted_runner_check() {
    local interruption_status=$1 snapshot_status=0
    if [[ -n "$runner_check_snapshot" ]]; then
        rm -f -- "$runner_check_snapshot" || snapshot_status=$?
    fi
    if (( runner_check_cleanup_required )); then
        printf '%s\n' \
            "Runner proof cleanup was interrupted; disposable project $runner_check_project may remain." \
            'Rerun the same make command to reconcile it before the next proof.' >&2
    fi
    if (( snapshot_status != 0 )); then
        printf 'The private Compose snapshot may also remain: %s\n' \
            "$runner_check_snapshot" >&2
    fi
    exit "$interruption_status"
}

cleanup_runner_check() {
    local primary_status=$? cleanup_status=0 evidence_status=0
    local snapshot_status=0
    trap - EXIT
    set +e
    if (( primary_status == 130 || primary_status == 143 )); then
        exit_interrupted_runner_check "$primary_status"
    fi

    if (( primary_status != 0 && runner_check_cleanup_required && \
        ! runner_check_assertions_passed )); then
        printf '%s\n' \
            "Runner proof failed; bounded evidence follows for project $runner_check_project." >&2
        run_runner_check_compose 60s ps -a >&2 || evidence_status=$?
        if (( evidence_status == 130 || evidence_status == 143 )); then
            exit_interrupted_runner_check "$evidence_status"
        fi
        evidence_status=0
        run_runner_check_compose 60s logs --no-color --tail 80 \
            "$runner_check_service" >&2 ||
            evidence_status=$?
        if (( evidence_status == 130 || evidence_status == 143 )); then
            exit_interrupted_runner_check "$evidence_status"
        fi
    fi
    if (( runner_check_cleanup_required )); then
        run_runner_check_compose 2m down --volumes --remove-orphans \
            >/dev/null 2>&1 || cleanup_status=$?
        if (( cleanup_status == 130 || cleanup_status == 143 )); then
            exit_interrupted_runner_check "$cleanup_status"
        fi
        if (( cleanup_status == 0 )); then
            runner_check_cleanup_required=0
            if (( primary_status != 0 && runner_check_assertions_passed )); then
                printf '%s\n' \
                    'Runner assertions passed; cleanup succeeded on retry.' >&2
            fi
        fi
    fi
    [[ -z "$runner_check_snapshot" ]] ||
        rm -f -- "$runner_check_snapshot" || snapshot_status=$?
    if (( snapshot_status == 130 || snapshot_status == 143 )); then
        exit_interrupted_runner_check "$snapshot_status"
    fi
    if (( cleanup_status != 0 )); then
        printf '%s\n' \
            "Warning: could not fully remove disposable runner proof project $runner_check_project." \
            'Rerun the same make command to reconcile it.' >&2
        (( primary_status != 0 )) || primary_status=$cleanup_status
    fi
    if (( snapshot_status != 0 )); then
        printf 'Warning: could not remove the private Compose snapshot: %s\n' \
            "$runner_check_snapshot" >&2
        (( primary_status != 0 )) || primary_status=$snapshot_status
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

    # A failed Compose call may have partially committed, so cleanup ownership
    # begins before the first requested mutation rather than after success.
    runner_check_cleanup_required=1
    run_runner_check_compose 2m down --volumes --remove-orphans
    run_runner_check_compose 3m up -d --no-build --pull never \
        "$runner_check_service"
    local runner_container
    runner_container="$(
        run_runner_check_compose 60s ps -q "$runner_check_service"
    )"
    [[ "$runner_container" =~ ^[0-9a-f]{64}$ ]] || fail \
        'Cannot complete runner proof: the disposable project did not identify exactly one runner container.'
    status=0
    run_runner_check_compose 10m run --rm --no-deps --no-TTY provider-check ||
        status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete runner proof: the provider-side composition probe did not complete successfully.'
    local runner_exit_status
    status=0
    runner_exit_status="$(run_bounded 30s docker wait "$runner_container")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete runner proof: the provider probe closed, but the runner terminal status was not observed within 30 seconds.'
    [[ "$runner_exit_status" == 72 ]] || fail \
        "Cannot complete runner proof: the runner returned $runner_exit_status after provider owner close; expected owner-loss status 72."
    runner_check_assertions_passed=1
    run_runner_check_compose 2m down --volumes --remove-orphans
    runner_check_cleanup_required=0
    status=0
    rm -f -- "$runner_check_snapshot" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete runner proof: runtime assertions passed, but the private Compose snapshot could not be removed: $runner_check_snapshot"
    runner_check_snapshot=''
    trap - EXIT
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

verify_g01_recovery_retirement() {
    local exit_status=$1 first_logs=$2
    local authored_failure=false line
    # The source-frame excerpt can repeat the reason; require the owning log
    # line to contain the correlated phase, error type and admitted diagnostic.
    while IFS= read -r line; do
        if [[ "$line" == *phase=projection*error_type=ServingExecutionError*'numerical values must be finite'* ]]; then
            authored_failure=true
            break
        fi
    done <<< "$first_logs"
    [[ "$first_logs" == *event=native_prediction_returned* && \
        "$authored_failure" == true && \
        "$first_logs" != *private-g01-projection-fault* ]] || fail \
        'Cannot complete G01 recovery proof: runner logs did not confirm native prediction followed by the injected, worker-authored finite-value projection failure.'
    # Runner.predict retires the socket on the failed frame. If that hangup
    # reaches the supervisor before its worker pidfd is ready, owner-loss 72
    # wins over the worker returning 70 (owner_session_supervisor.py:93-120).
    # Neither terminal status alone proves that the intended fault occurred.
    case "$exit_status" in
        70)
            [[ "$first_logs" == *'event=worker_exited returncode=70'* ]] || fail \
                'Cannot complete G01 recovery proof: exit 70 lacks the matching supervisor worker-exit event.'
            ;;
        72)
            [[ "$first_logs" == *event=owner_session_lost* ]] || fail \
                'Cannot complete G01 recovery proof: exit 72 lacks the matching supervisor owner-loss event.'
            ;;
        *) fail 'Cannot complete G01 recovery proof: the fault runner returned an unsupported terminal status; expected execution failure 70 or owner-loss 72.' ;;
    esac
    printf 'G01 output-failure retirement observed: container_exit=%s.\n' "$exit_status"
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
    local -a profiles=()
    # config filters inactive profiles. Include the reader in the snapshot,
    # retaining its opt-in profile so normal up still does not start it.
    [[ "$scenario" != g01-terminal-replay ]] || profiles=(--profile journal-check)
    run_bounded 60s docker compose -p "$project" \
        --project-directory "$repo_root" "$@" "${profiles[@]}" config
}

run_provider_check() (
    [[ $# -eq 1 ]] || fail \
        'provider proof requires exactly one repository-owned scenario'
    local scenario=$1
    [[ "$scenario" == nominal || "$scenario" == interpreter-outage || "$scenario" == g01-recovery || "$scenario" == g01-terminal-replay || "$scenario" == g01-start-replay ]] ||
        fail "unknown provider proof scenario: $scenario"
    [[ "$scenario" != g01-recovery || "$provider_product_selection" == g01_local ]] ||
        fail 'Cannot begin G01 recovery proof: this scenario requires the repository-owned g01_local product.'
    [[ "$scenario" != g01-terminal-replay || "$provider_product_selection" == g01_local ]] ||
        fail 'Cannot begin G01 terminal replay proof: this scenario requires the repository-owned g01_local product.'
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
    local fixture_init_container="$project-fixture-init"
    local fixture_init_effect_possible=0 project_effect_possible=0
    local scenario_start_attempted=0

    run_provider_check_compose() {
        local deadline=$1
        shift
        run_bounded "$deadline" docker compose -p "$project" \
            --project-directory "$repo_root" -f "$composition_snapshot" "$@"
    }

    run_g01_journal_check() {
        local phase=$1 fingerprint=$2 reader="$project-journal-check" observed_volume users remaining reader_status=0
        local query_status=0
        observed_volume="$(run_bounded 30s docker volume inspect --format \
            '{{index .Labels "com.docker.compose.project"}} {{index .Labels "com.docker.compose.volume"}} {{index .Labels "io.magnet.deployment"}}' \
            "${project}_terminal-outbox")" || query_status=$?
        (( query_status == 0 )) || exit_external_failure "$query_status" \
            'Cannot inspect the G01 proof journal: Docker could not verify the exact terminal volume labels. The reader was not started.'
        [[ "$observed_volume" == "$project terminal-outbox $project" ]] || fail \
            'Cannot inspect the G01 proof journal: terminal volume ownership does not match the disposable project.'
        query_status=0
        users="$(run_bounded 30s docker ps -q --no-trunc --filter "volume=${project}_terminal-outbox")" || query_status=$?
        (( query_status == 0 )) || exit_external_failure "$query_status" \
            'Cannot inspect the G01 proof journal: Docker could not identify its running volume users. The reader was not started.'
        [[ -z "$users" ]] || fail \
            'Cannot inspect the G01 proof journal: a running container still uses its terminal volume. The reader was not started.'
        query_status=0
        remaining="$(run_bounded 30s docker ps -a -q --no-trunc --filter "name=^/$reader$")" || query_status=$?
        (( query_status == 0 )) || exit_external_failure "$query_status" \
            'Cannot inspect the G01 proof journal: Docker could not check for its prior named reader. No reader was started.'
        [[ -z "$remaining" ]] || fail \
            'Cannot inspect the G01 proof journal: its named reader already exists. The disposable project must be reconciled before another reader starts.'
        run_provider_check_compose 60s run --rm --no-deps --no-TTY \
            --name "$reader" journal-check "journal-$phase" \
            /var/lib/magnet-provider/terminal --command-fingerprint "$fingerprint" || reader_status=$?
        (( reader_status == 0 )) || exit_external_failure "$reader_status" \
            'Cannot complete G01 terminal replay proof: the read-only journal witness did not verify the retained command and receipt facts.'
        query_status=0
        remaining="$(run_bounded 30s docker ps -a -q --no-trunc --filter "name=^/$reader$")" || query_status=$?
        (( query_status == 0 )) || exit_external_failure "$query_status" \
            'Cannot continue G01 terminal replay proof: Docker could not confirm the named journal reader retired. No replacement or Job release was authorized.'
        [[ -z "$remaining" ]] || fail \
            'Cannot continue G01 terminal replay proof: the one-off journal reader did not retire. No replacement or Job release was authorized.'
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
                'Rerun the same make command to reconcile Docker state, then inspect and remove the printed fixture path if it remains.' >&2 || true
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
                    # evidence it just detected. G01 product proofs keep logs
                    # private and retain service-state/cleanup diagnostics;
                    # default-product bounded log diagnostics are unchanged.
                    if [[ "$provider_product_selection" != g01_local ]]; then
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
                else
                    printf 'Warning: could not stop provider proof project %s; skipped mutable failure logs.\n' \
                        "$project" >&2 || true
                fi
            fi

            cleanup_status=0
            run_provider_check_compose 2m \
                down --timeout 0 --volumes --remove-orphans || cleanup_status=$?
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

    local operator_gid
    operator_gid="$(id -g)"
    [[ "$operator_gid" =~ ^(0|[1-9][0-9]*)$ ]] || fail \
        'Cannot begin provider proof: operator GID is not a non-negative integer. No disposable service was started.'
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
        --network none \
        --user "$operator_uid:$operator_gid" \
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

    local provider_fixture="$fixture_directory/provider"
    local peer_fixture="$fixture_directory/peer"
    local implementation_fixture="$provider_fixture/implementations"
    local secret_fixture="$provider_fixture/secrets"
    local secret_access="$repo_root/scripts/provider-secret-access.sh"
    require_source_file "$secret_access"
    # shellcheck source=scripts/provider-secret-access.sh
    source "$secret_access"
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
    local terminal_replay_hold='' next_job_hold=''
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
    if [[ "$scenario" == g01-terminal-replay ]]; then
        terminal_replay_hold="$peer_fixture/terminal-replay.hold"
        next_job_hold="$peer_fixture/next-job.hold"
        local marker
        for marker in "$terminal_replay_hold" "$next_job_hold"; do
            install -m 0600 /dev/null "$marker" || fail \
                'Cannot begin G01 terminal replay proof: a host-owned replay or next-Job hold could not be created. No service was started.'
            fixture_files+=("$marker")
        done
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
    setfacl -m "u::rwx,u:$provider_secret_uid:--x,g::---,m::--x,o::---" \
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
    if [[ "$scenario" == g01-terminal-replay ]]; then
        local terminal_peer_override="$fixture_directory/terminal-peer.yml"
        freeze_compose_snapshot "$terminal_peer_override" \
            $'services:\n  fixture:\n    command: [serve-terminal-replay, /fixture]' || fail \
            'Cannot begin G01 terminal replay proof: the private peer command could not be frozen. No service was started.'
        compose_files+=(-f "$terminal_peer_override")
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

    if [[ "$scenario" == g01-recovery ]]; then
        normal_composition_snapshot=$composition_snapshot
        composition_snapshot="$fixture_directory/compose-fault.yml"
        local fault_override="$fixture_directory/projection-fault.yml"
        freeze_compose_snapshot "$fault_override" \
            $'services:\n  runner-g01:\n    command: [/opt/g01/runner/serve.sh, --projection-failure-check]' || fail \
            'Cannot begin G01 recovery proof: the diagnostic runner command could not be frozen. No service was started.'
        status=0
        rendered_composition="$(
            run_bounded 60s docker compose -p "$project" \
                --project-directory "$repo_root" \
                -f "$normal_composition_snapshot" -f "$fault_override" config
        )" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot begin G01 recovery proof: Docker Compose could not render the fault topology. No service was started.'
        freeze_compose_snapshot "$composition_snapshot" "$rendered_composition" || fail \
            'Cannot begin G01 recovery proof: the fault topology could not be frozen. No service was started.'
    fi

    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision provider-proof
    [[ "$confirmed_revision" == "$revision" ]] || fail \
        'Cannot begin provider proof: the checkout revision changed after the disposable topology was rendered. No provider or runner service was started.'

    # From this point a failed Docker call may have partially committed.
    project_effect_possible=1
    run_provider_check_compose 2m down --timeout 0 --volumes --remove-orphans
    scenario_start_attempted=1
    run_provider_check_compose 3m up -d --no-build --pull never

    local fixture_container provider_container service container
    local -a runner_containers=()
    fixture_container="$(
        run_provider_check_compose 60s ps -q --no-trunc --all fixture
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
        "$fixture_container" "$provider_container" "${runner_containers[@]}"; do
        [[ "$observed" =~ ^[0-9a-f]{64}$ ]] || fail \
            'Cannot complete provider proof: the disposable project did not identify exactly one container per service.'
    done

    local observed_images expected_images
    local -a expected_image_records=("$fixture_image_id" "$provider_image_id")
    for key in "${product_implementation_refs[@]}"; do
        [[ -z "${product_runner_ref_by_implementation[$key]}" ]] ||
            expected_image_records+=("${runner_images[$key]}")
    done
    printf -v expected_images '%s\n' "${expected_image_records[@]}"
    expected_images=${expected_images%$'\n'}
    status=0
    observed_images="$(
        run_bounded 60s docker inspect --format '{{.Image}}' \
            "$fixture_container" "$provider_container" \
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
                    "$fixture_container" "$provider_container" \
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
                "Running states (fixture, provider, runners): ${participant_states//$'\n'/, }"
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
        local first_start_job_completed=0
        while (( SECONDS < start_deadline )); do
            status=0
            start_peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release the next G01 Job: bounded peer logs could not be inspected for start replay and first completion.'
            if [[ "$start_peer_logs" == *event=start_replay_receipt_sent* && \
                "$start_peer_logs" == *event=start_job_completion_receipt_sent* ]]; then
                first_start_job_completed=1
                break
            fi
            sleep 1
        done
        (( first_start_job_completed )) || fail \
            'Cannot release the next G01 Job: matching start replay and first prediction completion receipts were not observed within two minutes.'
        status=0
        start_runner_logs="$(run_bounded 30s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release the next G01 Job: bounded runner logs could not verify exactly one completed prediction.'
        verify_g01_prediction_count 1 "$start_runner_logs"
        status=0
        rm -- "$next_job_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 start replay: the first Job completed, but the next-Job hold could not be removed.'
    fi
    if [[ "$scenario" == g01-terminal-replay ]]; then
        local first_provider=$provider_container first_runner=${runner_containers[0]}
        local peer_logs first_logs replacement_logs provider_observation='' replacement_state
        local gate_deadline=$((SECONDS + 120)) commit_observed=0 redelivery_observed=0
        while (( SECONDS < gate_deadline )); do
            status=0
            peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot begin G01 process-loss replay: bounded peer logs could not be inspected for the initial commit event.'
            if [[ "$peer_logs" =~ event=terminal_committed_without_receipt\ command_fingerprint=(sha256:[0-9a-f]{64}) ]]; then
                terminal_fingerprint=${BASH_REMATCH[1]}
                commit_observed=1
            fi
            status=0
            provider_observation="$(run_bounded 5s docker exec "$first_provider" magnet-provider-product status 2>/dev/null)" || status=$?
            if (( status == 130 || status == 143 )); then exit "$status"; fi
            if (( status == 0 )) && [[ "$provider_observation" == unready:terminal_redelivery ]]; then
                redelivery_observed=1
            fi
            if (( commit_observed && redelivery_observed )); then break; fi
            sleep 1
        done
        (( commit_observed && redelivery_observed )) || fail \
            'Cannot begin G01 process-loss replay: the committed-without-receipt event and live terminal-redelivery status were not both observed within two minutes. Replay and the next Job remain held.'
        status=0
        run_bounded 30s docker kill --signal KILL "$first_provider" >/dev/null || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 process-loss replay: forced termination of the exact first provider was not confirmed. Replay and the next Job remain held.'
        status=0
        provider_status="$(run_bounded 30s docker wait "$first_provider")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot inspect the G01 replay journal: the first provider terminal status was not observed within 30 seconds.'
        [[ "$provider_status" == 137 ]] || fail \
            'Cannot complete G01 process-loss replay: the exact first provider did not report the expected forced-stop status 137.'
        status=0
        runner_status="$(run_bounded 45s docker wait "$first_runner")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 process-loss replay: the original runner terminal status was not observed within 45 seconds.'
        [[ "$runner_status" == 72 ]] || fail \
            'Cannot complete G01 process-loss replay: the original runner did not retire with owner-loss status 72.'
        status=0
        first_logs="$(run_bounded 30s docker logs --tail 80 "$first_runner" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot verify G01 process-loss replay: bounded original-runner logs could not be inspected for the prediction count.'
        verify_g01_prediction_count 1 "$first_logs"
        run_g01_journal_check pending "$terminal_fingerprint"

        status=0
        run_provider_check_compose 3m up -d --no-build --pull never --no-deps \
            --force-recreate runner-g01 provider || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 terminal replay: provider/runner replacement did not complete. Replay and the next Job remain held.'
        status=0
        container="$(run_provider_check_compose 60s ps -q --no-trunc --all runner-g01)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release G01 terminal replay: the replacement runner identity could not be queried.'
        status=0
        provider_container="$(run_provider_check_compose 60s ps -q --no-trunc --all provider)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release G01 terminal replay: the replacement provider identity could not be queried.'
        [[ "$container" =~ ^[0-9a-f]{64}$ && "$container" != "$first_runner" && \
            "$provider_container" =~ ^[0-9a-f]{64}$ && "$provider_container" != "$first_provider" ]] || fail \
            'Cannot release G01 terminal replay: Docker did not identify distinct replacement provider and runner containers.'
        status=0
        replacement_state="$(run_bounded 30s docker inspect --format '{{.Image}} {{.State.Running}}' "$provider_container" "$container")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release G01 terminal replay: replacement image and running-state evidence could not be inspected.'
        [[ "$replacement_state" == "$provider_image_id true"$'\n'"${runner_images[g01]} true" ]] || fail \
            'Cannot release G01 terminal replay: a replacement is not running its selected immutable image.'
        runner_containers[0]=$container
        gate_deadline=$((SECONDS + 120))
        local held_observed=0
        while (( SECONDS < gate_deadline )); do
            status=0
            peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release G01 terminal replay: bounded peer logs could not be inspected for the held-replay event.'
            if [[ "$peer_logs" == *event=terminal_replay_held* ]]; then held_observed=1; break; fi
            sleep 1
        done
        (( held_observed )) || fail \
            'Cannot release G01 terminal replay: no exact resend received a peer 503 write while held within two minutes. The next Job remains held.'
        status=0
        rm -- "$terminal_replay_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 terminal replay: its host-owned replay hold could not be removed. The next Job remains held.'
        gate_deadline=$((SECONDS + 120))
        local replay_observed=0
        while (( SECONDS < gate_deadline )); do
            status=0
            peer_logs="$(run_bounded 5s docker logs --tail 80 "$fixture_container" 2>&1)" || status=$?
            (( status == 0 )) || exit_external_failure "$status" \
                'Cannot release the next G01 Job: bounded peer logs could not be inspected for the replay receipt event.'
            if [[ "$peer_logs" == *event=terminal_replay_receipt_sent* ]]; then
                replay_observed=1
                break
            fi
            sleep 1
        done
        (( replay_observed )) || fail \
            'Cannot release the next G01 Job: the peer did not send a matching exact-command replay receipt within two minutes.'
        status=0
        replacement_logs="$(run_bounded 30s docker logs --tail 80 "$container" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot release the next G01 Job: bounded replacement-runner logs could not be inspected for recomputation.'
        verify_g01_prediction_count 0 "$replacement_logs"
        status=0
        rm -- "$next_job_hold" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot continue G01 terminal replay: the replay receipt was sent, but the next-Job hold could not be removed.'
        printf 'G01 terminal replay used distinct provider/runner containers without repeating the first prediction.\n'
    fi
    if [[ "$scenario" == g01-recovery ]]; then
        local first_runner=${runner_containers[0]} first_logs peer_logs replacement_image_state
        status=0
        runner_status="$(run_bounded 5m docker wait "$first_runner")" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete G01 recovery proof: the first runner terminal status was not observed within five minutes.'
        status=0
        first_logs="$(run_bounded 30s docker logs --tail 80 "$first_runner" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete G01 recovery proof: bounded logs from the exited runner could not be collected.'
        verify_g01_recovery_retirement "$runner_status" "$first_logs"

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
    status=0
    fixture_status="$(run_bounded 10m docker wait "$fixture_container")" || \
        status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider proof: the fixture terminal status was not observed within 10 minutes.'
    [[ "$fixture_status" == 0 ]] || fail \
        "Cannot complete provider proof: the fixture rejected or did not observe the completed Job (exit $fixture_status)."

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
    for index in "${!runner_containers[@]}"; do
        status=0
        runner_status="$(
            run_bounded 45s docker wait "${runner_containers[$index]}"
        )" || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        (( status == 0 )) || exit_external_failure "$status" \
            "Cannot complete provider proof: the provider exited cleanly, but ${runner_services[$index]} owner-loss status was not observed within 45 seconds."
        [[ "$runner_status" == 72 ]] || fail \
            "Cannot complete provider proof: ${runner_services[$index]} returned $runner_status after provider owner close; expected owner-loss status 72."
    done
    if [[ "$scenario" == g01-terminal-replay ]]; then
        local final_runner_logs
        status=0
        final_runner_logs="$(run_bounded 30s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete G01 terminal replay proof: bounded final-runner logs could not be inspected for the next-Job prediction count.'
        verify_g01_prediction_count 1 "$final_runner_logs"
        run_g01_journal_check confirmed "$terminal_fingerprint"
    fi
    if [[ "$scenario" == g01-start-replay ]]; then
        local final_start_logs
        status=0
        final_start_logs="$(run_bounded 30s docker logs --tail 80 "${runner_containers[0]}" 2>&1)" || status=$?
        (( status == 0 )) || exit_external_failure "$status" \
            'Cannot complete G01 start replay proof: bounded final-runner logs could not verify one prediction for each Job.'
        verify_g01_prediction_count 2 "$final_start_logs"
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

resolve_localhost_ca_certificate() {
    [[ "${PROVIDER_LOCALHOST:-0}" == 1 ]] || return 0
    local input=${LOCALHOST_CA_CERTIFICATE_INPUT:-}
    [[ "$input" == /* ]] ||
        fail 'LOCALHOST_CA_CERTIFICATE must be an absolute path'
    [[ -f "$input" && ! -L "$input" ]] ||
        fail "expected a regular non-symlink localhost CA certificate: $input"

    local certificate status=0
    certificate="$(realpath -e -- "$input")" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot resolve the selected localhost CA certificate: $input"
    printf '%s\n' "$certificate"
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
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$bundle/secrets/provider.signing.private.json"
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
    [[ $# -eq 8 ]] || fail \
        'selected deployment renderer received incomplete inputs'
    local deployment=$1 provider_image=$2 localhost_ca=$3 platform=$4 bundle=$5
    local targets_name=$6 images_name=$7 gpus_name=$8
    local -a compose_files=()
    export_frozen_provider_inputs \
        "$deployment" "$provider_image" "$platform" "$bundle" || return
    append_frozen_product_compose_files \
        "$targets_name" "$images_name" "$gpus_name" "$bundle" compose_files || return
    [[ -z "$localhost_ca" ]] || append_localhost_compose \
        compose_files "$bundle/config/server-a-ca.crt" || return
    render_selected_compose_files "$deployment" compose_files
)

freeze_implementation_input_bundle() {
    local key=$1 _manifest=$2 live_config=$3 secret_root=$4 stage=$5
    freeze_provider_input_file \
        "$live_config/implementations/$key.toml" \
        "$stage/config/implementations/$key.toml" || return
    freeze_provider_input_directory \
        "$secret_root/implementations/$key" \
        "$stage/secrets/implementations/$key"
}

stage_deployment_input_bundle() {
    local -n stage_output=$1 bundle_output=$2
    local deployment=$3 localhost_ca=$4
    local secret_root="$repo_root/secrets/deployments/$deployment"
    local bundle_root="$secret_root/bundles"
    local live_config="$repo_root/config/deployments/$deployment"
    command -v setfacl >/dev/null && command -v getfacl >/dev/null || fail \
        'Cannot freeze provider inputs: host commands setfacl and getfacl are required; install the acl package.'
    if [[ -e "$bundle_root" || -L "$bundle_root" ]]; then
        [[ -d "$bundle_root" && ! -L "$bundle_root" ]] ||
            fail "provider input bundle root is not a regular directory: $bundle_root"
    else
        install -d -m 0700 -- "$bundle_root" || return
    fi
    [[ "$(stat -Lc '%u %a' -- "$bundle_root")" == "$operator_uid 700" ]] ||
        fail "provider input bundle root must be operator-owned mode 0700: $bundle_root"

    stage_output="$(mktemp -d "$bundle_root/.staging.XXXXXXXXXX")" || return
    bundle_output="$bundle_root/generation-${stage_output##*.staging.}"
    install -d -m 0700 -- "$stage_output/config/implementations" \
        "$stage_output/secrets/implementations" || return
    freeze_provider_input_file \
        "$live_config/provider.toml" "$stage_output/config/provider.toml" || return
    freeze_provider_input_file \
        "$live_config/deployment.toml" \
        "$stage_output/config/deployment.toml" || return
    visit_provider_implementations freeze_implementation_input_bundle \
        "$live_config" "$secret_root" "$stage_output" || return
    freeze_provider_input_file \
        "$secret_root/provider.signing.private.json" \
        "$stage_output/secrets/provider.signing.private.json" || return
    [[ -z "$localhost_ca" ]] || freeze_provider_input_file \
        "$localhost_ca" "$stage_output/config/server-a-ca.crt"
}

publish_deployment_input_bundle() {
    local stage=$1 bundle=$2
    chmod 0500 -- \
        "$stage" "$stage/config" "$stage/config/implementations" \
        "$stage/secrets" "$stage/secrets/implementations" || return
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
    chmod -R u+w -- "$path" || return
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

export_implementation_provider_inputs() {
    local key=$1 _manifest=$2 deployment=$3
    local binding_environment secret_environment
    local binding="$repo_root/config/deployments/$deployment/implementations/$key.toml"
    local secret="$repo_root/secrets/deployments/$deployment/implementations/$key"
    require_source_file "$binding" || return
    require_source_directory "$secret" || return
    implementation_binding_config_environment binding_environment "$key"
    implementation_secret_root_environment secret_environment "$key"
    export "$binding_environment=$binding" "$secret_environment=$secret"
}

export_implementation_runner_inputs() {
    local key=$1 runner=$2 target=$3 revision=$4 platform=$5 gpu=$6
    local image image_environment gpu_environment
    read_runner_compose_environments \
        image_environment gpu_environment "$runner"
    resolve_preview_runner_image image "$runner" "$target" \
        "$revision" "$platform" || return
    gpu="$(select_configured_runner_gpu_device \
        "$runner" "$target" "$gpu_environment" "$gpu")" || return
    export_runner_compose_inputs "$image_environment" "$image" \
        "$gpu_environment" "$gpu" || return
}

append_implementation_runner() {
    local key=$1 _manifest=$2 runner=$3 targets=$4
    local revision=$5 platform=$6 files_name=$7 target gpu
    read_implementation_target target gpu "$targets" "$key" || return
    export_implementation_runner_inputs \
        "$key" "$runner" "$target" "$revision" "$platform" "$gpu" || return
    append_runner_compose_files "$files_name" "$runner" "$target" || return
}

append_implementation_provider() {
    local key=$1 manifest=$2 deployment=$3 files_name=$4
    local -n compose_output=$files_name
    local contribution="${manifest%/*}/provider.compose.yml"
    export_implementation_provider_inputs \
        "$key" "$manifest" "$deployment" || return
    require_source_file "$contribution" || return
    compose_output+=(-f "$contribution")
}

export_provider_render_inputs() {
    local deployment=$1 image=$2 platform=$3
    local provider_config="$repo_root/config/deployments/$deployment/provider.toml"
    local signing_credential="$repo_root/secrets/deployments/$deployment/provider.signing.private.json"
    require_source_file "$provider_config" || return
    require_source_file "$signing_credential" || return
    export IMAGE_PLATFORM="$platform" PROVIDER_IMAGE_REF="$image" || return
    export PROVIDER_CONFIG_PATH="$provider_config" || return
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$signing_credential" || return
    export PROVIDER_DEPLOYMENT="$deployment" || return
    export PROVIDER_STOP_GRACE_SECONDS="$provider_stop_grace_seconds" || return
    export PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS="$provider_maximum_shutdown_drain_seconds" || return
    export PROVIDER_STARTUP_WAIT_SECONDS="$provider_startup_wait_seconds"
}

render_selected_compose_files() {
    local deployment=$1
    local -n files=$2
    local rendered status=0
    rendered="$(run_bounded 60s docker compose \
        -p "$deployment_project_prefix-$deployment" \
        --project-directory "$repo_root" "${files[@]}" config)" || status=$?
    (( status == 0 )) || return "$status"
    [[ -n "$rendered" ]] || fail \
        'Cannot render the selected provider deployment: Docker Compose returned an empty composition. No runtime state was changed.'
    printf '%s\n' "$rendered"
}

append_product_compose_files() {
    local targets=$1 revision=$2 platform=$3 deployment=$4 files_name=$5
    local -n files=$files_name
    visit_runner_backed_implementations append_implementation_runner \
        "$targets" "$revision" "$platform" "$files_name" || return
    require_source_file "$provider_compose" || return
    files+=(-f "$provider_compose")
    visit_provider_implementations append_implementation_provider \
        "$deployment" "$files_name" || return
    require_source_file "$provider_deployment_compose" || return
    files+=(-f "$provider_deployment_compose")
}

append_localhost_compose() {
    local -n files=$1
    local certificate=$2
    [[ -n "$certificate" ]] || return 0
    require_source_file "$provider_localhost_compose" || return
    export LOCALHOST_CA_CERTIFICATE_PATH="$certificate" || return
    files+=(-f "$provider_localhost_compose")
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

render_deployment_preview() (
    [[ $# -eq 6 ]] || fail 'deployment renderer received incomplete inputs'
    local deployment=$1 targets=$2 provider_image=$3
    local localhost_ca=$4 platform=$5 revision=$6
    local -a compose_files=()
    export_provider_render_inputs "$deployment" "$provider_image" "$platform" || return
    append_product_compose_files \
        "$targets" "$revision" "$platform" "$deployment" compose_files || return
    append_localhost_compose compose_files "$localhost_ca" || return
    render_selected_compose_files "$deployment" compose_files || return
)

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
    image_output="$(
        "$local_image_reference" provider "$input_id"
    )" || return
}

publish_deployment_preview() {
    local deployment=$1 targets=$2 provider_image=$3 localhost_ca=$4
    local platform=$5 revision=$6 rendered_config status=0
    rendered_config="$(
        render_deployment_preview \
            "$deployment" "$targets" "$provider_image" \
            "$localhost_ca" "$platform" "$revision"
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: selected implementation inputs or Docker Compose could not be resolved. No runtime state was changed and no preview was published.'
    printf '%s\n' "$rendered_config"
}

render_deployment_config() {
    local platform=${IMAGE_PLATFORM:-}
    [[ "$platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot render provider deployment config: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$local_image_reference"
    local deployment targets localhost_ca revision provider_image
    resolve_initialized_deployment deployment || exit $?
    load_deployment_product_declaration "$deployment" || exit $?
    targets="$repo_root/config/deployments/$deployment/deployment.toml"
    require_source_file "$targets"
    require_deployment_targets "$targets"
    localhost_ca="$(resolve_localhost_ca_certificate)"
    read_preview_revision revision
    resolve_preview_provider_image provider_image "$revision" "$platform"
    publish_deployment_preview \
        "$deployment" "$targets" "$provider_image" \
        "$localhost_ca" "$platform" "$revision"
}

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
        if [[ "$volume_name" == "${project}_${logical}" ]] && \
            { product_declares_runner_volume "$logical" || [[ "$logical" == terminal-outbox ]]; }; then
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

remove_obsolete_provider_state_volume() {
    local deployment=$1 project=$2
    local volume_name="${project}_provider-state" record status=0
    record="$(
        run_bounded 60s docker volume ls \
            --filter "name=$volume_name" \
            --format '{{.Name}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.volume"}}\t{{.Label "io.magnet.deployment"}}'
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Provider replacement reached healthy readiness, but Docker could not inspect the obsolete provider-state volume.' \
        'The new provider is serving and does not use that volume.'
    [[ -n "$record" ]] || return 0

    local observed_name observed_project logical observed_deployment extra
    IFS=$'\t' read -r observed_name observed_project logical \
        observed_deployment extra <<< "$record"
    [[ "$record" != *$'\n'* && \
        "$observed_name" == "$volume_name" && \
        "$observed_project" == "$project" && \
        "$logical" == provider-state && \
        "$observed_deployment" == "$deployment" && \
        -z "${extra:-}" ]] || fail \
            'Provider replacement reached healthy readiness, but the obsolete provider-state volume did not carry this deployment ownership receipt.' \
            'The new provider is serving and the untrusted volume was not removed.'

    status=0
    run_bounded 60s docker volume rm "$volume_name" >/dev/null || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Provider replacement reached healthy readiness, but the obsolete provider-state volume could not be removed.' \
        'The new provider is serving and does not use that volume.'
}

# A timed-out Compose client can leave its still-running --rm validator behind.
# Reconcile only that operation's complete receipt; a name collision alone must
# never become removal authority.
reconcile_owned_provider_validation_container() {
    local deployment=$1 project=$2 container_name=$3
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
        "Cannot reconcile provider startup validation: Docker could not inspect reserved container $container_name. No existing provider was stopped."
    [[ -n "$record" ]] || return 0

    local container_id observed_name observed_project service oneoff checkout
    local observed_deployment operation extra
    IFS=$'\t' read -r container_id observed_name observed_project service \
        oneoff checkout observed_deployment operation extra <<< "$record"
    [[ "$record" != *$'\n'* && \
        "$container_id" =~ ^[0-9a-f]{64}$ && \
        "$observed_name" == "$container_name" && \
        "$observed_project" == "$project" && \
        "$service" == provider && "$oneoff" == True && \
        "$checkout" == "$repo_root" && \
        "$observed_deployment" == "$deployment" && \
        "$operation" == "$provider_validation_operation" && \
        -z "${extra:-}" ]] || fail \
            "Cannot reconcile provider startup validation: reserved container name $container_name is occupied by foreign or malformed state. No container was removed and no existing provider was stopped."

    local removal_status=0
    run_bounded 60s docker rm -f "$container_id" >/dev/null || \
        removal_status=$?
    if (( removal_status == 130 || removal_status == 143 )); then
        exit_external_failure "$removal_status" \
            "Provider startup-validation cleanup was interrupted; reserved container $container_name may remain. No existing provider was stopped." \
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
            "Provider startup-validation cleanup confirmation was interrupted; removal of reserved container $container_name is uncertain. No existing provider was stopped." \
            'Rerun the same provider deployment operation to reconcile it.'
    fi
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot reconcile provider startup validation: Docker could not confirm removal of $container_name. No existing provider was stopped."
    if [[ -n "$remaining" ]]; then
        (( removal_status != 0 )) || removal_status=2
        exit_external_failure "$removal_status" \
            "Cannot reconcile provider startup validation: reserved container $container_name remains after removal was requested. No existing provider was stopped."
    fi
}

# Ownership was admitted before this call. Compose stop success alone cannot
# prove graceful drain: any captured provider must be stably non-running, and a
# provider captured while running must also prove a clean, non-OOM exit before
# runner work.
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
        stop --timeout "$provider_stop_grace_seconds" provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider replacement: stopping the current provider did not complete successfully, so its final state is uncertain.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

    [[ -n "$incumbent_id" ]] || return 0

    local stopped_record stopped_state stopped_exit_code stopped_oom_killed
    status=0
    stopped_record="$(
        run_bounded 60s docker inspect \
            --format $'{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}' \
            "$incumbent_id"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider replacement: the provider stop completed, but Docker could not inspect the captured provider afterward.' \
        'Runner reconciliation was not attempted; the existing runner may already be exiting or restarting after provider owner-session loss.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    IFS=$'\t' read -r stopped_state stopped_exit_code stopped_oom_killed \
        extra <<< "$stopped_record"
    [[ "$stopped_record" != *$'\n'* && \
        ( "$stopped_state" == created || "$stopped_state" == exited ) && \
        "$stopped_exit_code" =~ ^(0|[1-9][0-9]*)$ && \
        ( "$stopped_oom_killed" == false || "$stopped_oom_killed" == true ) && \
        -z "${extra:-}" ]] || fail \
            'Cannot continue provider replacement: Docker did not prove that the captured provider became stably non-running.' \
            'Runner reconciliation was not attempted; the existing runner may already be exiting or restarting after provider owner-session loss.' \
            "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
    if [[ "$incumbent_state" == running && \
        ( "$stopped_state" != exited || "$stopped_exit_code" != 0 || \
            "$stopped_oom_killed" != false ) ]]; then
        fail \
            "Cannot continue provider replacement: the running provider stopped with exit code $stopped_exit_code (OOM-killed: $stopped_oom_killed), so graceful drain was not proved." \
            'The provider is now stopped. Runner reconciliation was not attempted; the existing runner may already be exiting or restarting after provider owner-session loss.' \
            'After inspecting provider status and logs, rerun the same up command to recover from the retained state.' \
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
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot begin provider replacement: IMAGE_PLATFORM must be supplied by make as OS/architecture. No existing provider was stopped.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$image_identity_resolver"
    require_source_executable "$local_image_reference"

    local deployment
    resolve_initialized_deployment deployment || exit $?
    local localhost_ca_certificate
    localhost_ca_certificate="$(resolve_localhost_ca_certificate)"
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
    local bundle_may_be_referenced=0
    cleanup_deployment_up() {
        local operation_status=$? cleanup_status=0
        trap - EXIT
        if [[ -n "$bundle_stage" && \
            ( -e "$bundle_stage" || -L "$bundle_stage" ) ]]; then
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
                "$bundle_directory" >&2 || true
        fi
        exit "$operation_status"
    }

    trap cleanup_deployment_up EXIT
    umask 077
    status=0
    stage_deployment_input_bundle \
        bundle_stage bundle_directory "$deployment" \
        "$localhost_ca_certificate" || status=$?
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
            "$deployment" "$provider_image_id" "$localhost_ca_certificate" \
            "$image_platform" "$bundle_directory" \
            selected_targets runner_images selected_gpus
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
    local validation_container="$project-startup-validation"
    reconcile_owned_provider_validation_container \
        "$deployment" "$project" "$validation_container"
    require_deployment_resource_ownership "$deployment" "$project"

    status=0
    # A timed-out validator can survive its client. From this point onward the
    # generation stays available until container ownership can be inspected.
    bundle_may_be_referenced=1
    run_captured_deployment_compose 60s "$project" "$composition_snapshot" \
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

    # Successful --rm owns normal validator retirement. Re-admission proves
    # no foreign or one-off project container remains and any canonical
    # retained volumes still carry this deployment's ownership receipt.
    require_deployment_resource_ownership "$deployment" "$project"

    stop_provider_and_require_stable_stop \
        "$deployment" "$project" "$composition_snapshot"

    reconcile_selected_runners \
        "$project" "$composition_snapshot" runner_images "$deployment"

    status=0
    run_captured_deployment_compose 3m "$project" "$composition_snapshot" \
        up -d --wait --wait-timeout "$provider_startup_wait_seconds" \
        --no-deps --no-build --pull never --force-recreate provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot complete provider replacement: exact runners were verified, but healthy provider readiness was not confirmed.' \
        'Provider startup may be partial; its current state is uncertain.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment" \
        "Follow logs with: make provider/logs DEPLOYMENT=$deployment"
    require_running_service_image \
        "$project" "$composition_snapshot" provider "$provider_image_id" \
        'Provider startup reported healthy readiness and exact runners were verified; the deployment may already be serving jobs.' \
        "$deployment"
    remove_obsolete_provider_state_volume "$deployment" "$project"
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
        "  Install API credential: make provider/credential/install DEPLOYMENT=$deployment"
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

inspect_deployment_journal() {
    local deployment project revision input_id image_ref image_id
    resolve_observed_deployment deployment
    project="$deployment_project_prefix-$deployment"
    acquire_runtime_lock "$project" "provider deployment operation for DEPLOYMENT=$deployment"
    require_source_executable "$image_build_inputs"
    require_source_executable "$local_image_reference"
    require_source_executable "$image_identity_resolver"
    require_source_file "$repo_root/scripts/provider-journal-inspect.py"
    require_source_file "$repo_root/magnet_provider/inspection_document.py"
    read_preview_revision revision
    local inspection_product
    if [[ "$action" == journal-inspect && "${READER_PRODUCT_INPUT_ORIGIN:-}" == 'command line' ]]; then
        # This package supplies the generic offline reader, not PRODUCT policy
        # or API authority. Explicit recovery must not depend on damaged targets.
        inspection_product="$(admit_provider_product "$repo_root" "${READER_PRODUCT_INPUT:-}")" || return
        printf 'Using read-only journal reader package %s; deployment product identity is unchanged.\n' \
            "$inspection_product" >&2
    else
        inspection_product="$(read_deployment_product "$repo_root" "$deployment")" || {
            local selection_status=$?
            (( selection_status != 130 && selection_status != 143 )) || return "$selection_status"
            [[ "$action" != journal-inspect ]] || printf '%s\n' \
                'Cannot select a journal reader from saved targets. Restore deployment.toml or supply READER_PRODUCT=<product> for an existing current reader image; this permits read-only inspection only.' >&2
            return "$selection_status"
        }
    fi
    input_id="$("$image_build_inputs" id provider "$revision" "$IMAGE_PLATFORM" "$inspection_product")" || return
    image_ref="$("$local_image_reference" provider "$input_id")" || return
    image_id="$("$image_identity_resolver" provider "$image_ref" "$input_id")" ||
        fail "Required inspection image is unavailable locally. Build it with: make provider/image/build PRODUCT=$inspection_product"
    local -a archive_arguments=()
    if [[ "$action" == journal-archive-closed ]]; then
        local provider_config="$repo_root/config/deployments/$deployment/provider.toml"
        local signing_credential="$repo_root/secrets/deployments/$deployment/provider.signing.private.json"
        local ca="$repo_root/config/deployments/$deployment/server-a-ca.crt"
        require_source_file "$provider_config"
        require_source_file "$signing_credential"
        if [[ -e "$ca" ]]; then require_source_file "$ca"; else ca=''; fi
        [[ -n "${ARCHIVE_KEY_INPUT:-}" && -n "${ARCHIVE_ATTEMPT_INPUT:-}" && -n "${ARCHIVE_DIGEST_INPUT:-}" && -n "${ARCHIVE_REASON_INPUT:-}" ]] ||
            fail 'Supply PROVIDER_ATTEMPT_KEY, EXECUTION_ATTEMPT_REF, RECORD_DIGEST and REASON from inspection and investigation.'
        archive_arguments=("$ARCHIVE_KEY_INPUT" "$ARCHIVE_ATTEMPT_INPUT" "$ARCHIVE_DIGEST_INPUT" "$ARCHIVE_REASON_INPUT" "$provider_config" "$signing_credential" "$ca" "$provider_maximum_shutdown_drain_seconds")
    fi
    python3 -B -P "$repo_root/scripts/provider-journal-inspect.py" \
        "$repo_root" "$project" "$deployment" "$image_id" "${archive_arguments[@]}"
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
            --format '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}'
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin provider teardown: Docker could not inspect deployment project $project. No container was intentionally changed."

    local row container_id service observed_project checkout
    local observed_deployment oneoff extra
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r container_id service observed_project checkout \
            observed_deployment oneoff extra <<< "$row"
        [[ "$container_id" =~ ^[0-9a-f]{64}$ && \
            "$service" =~ ^[a-z0-9][a-z0-9_.-]*$ && \
            "$observed_project" == "$project" && \
            "$checkout" == "$repo_root" && \
            "$observed_deployment" == "$deployment" && \
            ( "$oneoff" == True || "$oneoff" == False ) && \
            -z "${extra:-}" ]] || fail \
                "Cannot begin provider teardown: project $project contains a container whose ownership record is foreign or malformed." \
                'No container was intentionally changed.'
        # Teardown accepts broken but owned topology. In particular, an old
        # one-off or retired service must not make the recovery operation
        # depend on the runner definition that originally created it.
    done <<< "$snapshot"

    status=0
    run_teardown_compose "$project" \
        stop --timeout "$provider_stop_grace_seconds" provider || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot continue provider teardown: the provider stop did not complete successfully within its drain fence, so terminal-delivery state is uncertain.' \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"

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
    local row service service_field oneoff_field deployment_field id_field image_field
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
            [[ "$service" == provider || \
                -n "${runner_counts[$service]+declared}" ]] ||
                fail "Cannot complete provider status: project $project contains an unknown service."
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
    provider-check|provider-interpreter-outage-check|provider-g01-recovery-check|provider-g01-terminal-replay-check|provider-g01-start-replay-check)
        load_provider_product_proof
        ;;
    init) load_provider_product_declaration ;;
esac

case "$action" in
    config) render_deployment_config ;;
    down) run_deployment_down ;;
    journal-inspect|journal-archive-closed) inspect_deployment_journal ;;
    init) initialize_deployment ;;
    list) list_deployments ;;
    provider-build) build_provider_image ;;
    provider-check) run_provider_check nominal ;;
    provider-g01-recovery-check) run_provider_check g01-recovery ;;
    provider-g01-terminal-replay-check) run_provider_check g01-terminal-replay ;;
    provider-g01-start-replay-check) run_provider_check g01-start-replay ;;
    provider-interpreter-outage-check) \
        run_provider_check interpreter-outage ;;
    provider-logs) follow_deployment_logs provider provider ;;
    runner-build) build_runner_image ;;
    runner-check) run_runner_check ;;
    runner-logs) follow_runner_logs ;;
    status) run_deployment_status ;;
    up) run_deployment_up ;;
esac
