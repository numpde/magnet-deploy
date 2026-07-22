#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own deployable provider/runner image publication plus named-deployment
# filesystem setup, runtime observation, and bounded teardown. Make remains
# the public operator surface and passes one repository-owned action.

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

[[ $# -eq 1 ]] ||
    fail 'repository operation dispatcher expects exactly one internal action; use make help for public commands'
readonly action=$1
[[ "$action" == init || "$action" == list || "$action" == status || \
    "$action" == provider-logs || "$action" == runner-logs || \
    "$action" == down || "$action" == provider-build || \
    "$action" == runner-build || "$action" == config ]] ||
    fail "unknown repository operation: $action"

reject_command_line_input() {
    local name=$1 origin=$2
    [[ "$origin" != 'command line' ]] ||
        fail "$name is not an input to repository operation '$action'"
}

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
    init|status|provider-logs|runner-logs|down) reject_non_deployment_inputs ;;
    list|provider-build) reject_deployment_and_runner_inputs ;;
    runner-build)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
        reject_command_line_input GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}"
        reject_command_line_input LOCALHOST_CA_CERTIFICATE \
            "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}"
        ;;
    config)
        [[ "${PROVIDER_LOCALHOST:-0}" == 0 || \
            "${PROVIDER_LOCALHOST:-0}" == 1 ]] ||
            fail 'PROVIDER_LOCALHOST must be supplied by make as 0 or 1'
        if [[ "${PROVIDER_LOCALHOST:-0}" == 1 ]]; then
            [[ "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" == \
                'command line' ]] ||
                fail 'LOCALHOST_CA_CERTIFICATE must be set on the make command line for a localhost deployment preview'
        elif [[ "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" == \
            'command line' ]]; then
            fail \
                'LOCALHOST_CA_CERTIFICATE is accepted only by provider/deployment/config/localhost or provider/deployment/up/localhost'
        fi
        ;;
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

readonly provider_teardown_compose="$repo_root/compose/provider-teardown.yml"
readonly provider_compose="$repo_root/compose/provider.yml"
readonly provider_deployment_compose="$repo_root/compose/provider-deployment.yml"
readonly provider_localhost_compose="$repo_root/compose/provider-localhost.yml"
readonly image_build_inputs="$repo_root/scripts/image-build-inputs.sh"
readonly image_identity_resolver="$repo_root/scripts/resolve-image-identity.sh"
readonly local_image_reference="$repo_root/scripts/local-image-reference.sh"
readonly provider_startup_wait_seconds=120
readonly provider_maximum_shutdown_drain_seconds=330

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

acquire_deployment_lock() {
    local project=$1 runtime_directory lock_path status=0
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

    lock_path="$runtime_directory/$project.lock"
    if [[ ! -e "$lock_path" && ! -L "$lock_path" ]]; then
        (umask 077; set -o noclobber; : > "$lock_path") 2>/dev/null || status=$?
        if (( status == 130 || status == 143 )); then
            exit "$status"
        fi
        if (( status != 0 )) && [[ ! -e "$lock_path" && ! -L "$lock_path" ]]; then
            fail "cannot create the provider deployment lock: $lock_path"
        fi
    fi
    [[ -f "$lock_path" && ! -L "$lock_path" && \
        "$(stat -Lc '%u %a' -- "$lock_path")" == "$operator_uid 600" ]] ||
        fail "expected a same-UID mode-0600 deployment lock: $lock_path"
    status=0
    exec 9>>"$lock_path"
    flock -x -w 60 9 || status=$?
    case "$status" in
        0) ;;
        1) fail "provider deployment operation is busy after 60 seconds: $project" ;;
        130|143) exit "$status" ;;
        *) exit_external_failure "$status" \
            "cannot acquire the provider deployment lock: $lock_path" ;;
    esac
}

run_teardown_compose() {
    local project=$1
    shift
    run_bounded 11m docker compose -p "$project" \
        --project-directory "$repo_root" -f "$provider_teardown_compose" "$@"
}

capture_clean_checkout_revision() {
    local -n captured_revision=$1
    local component=$2
    [[ "$component" == provider || "$component" == runner ]] ||
        fail "unknown image-build component: $component"
    local revision_before revision_after checkout_status status=0
    revision_before="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot begin $component image build: Git could not identify the checkout revision. No Docker image build was started."
    [[ "$revision_before" =~ ^[0-9a-f]{40}$ ]] || fail \
        "Cannot begin $component image build: Git returned a malformed checkout revision. No Docker image build was started."

    status=0
    checkout_status="$(
        git -C "$repo_root" status --porcelain=v1 --untracked-files=all
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot begin $component image build: Git could not inspect the checkout. No Docker image build was started."

    status=0
    revision_after="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        "Cannot begin $component image build: Git could not confirm the checkout revision. No Docker image build was started."
    [[ "$revision_after" == "$revision_before" ]] || fail \
        "Cannot begin $component image build: the checkout revision changed during admission. No Docker image build was started."
    [[ -z "$checkout_status" ]] || fail \
        "Cannot begin $component image build: the checkout has uncommitted or untracked changes. No Docker image build was started." \
        'Inspect them with: git status --short'
    captured_revision=$revision_before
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

# An already-admitted Git revision crosses this boundary only as a verified
# local image identity. Private capture state is removed before success is
# reported; failures preserve whether Docker may have changed the local tag.
build_captured_image() {
    [[ $# -ge 3 ]] || fail 'captured image build received incomplete inputs'
    local component=$1 revision=$2 image_platform=$3
    shift 3
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
        fail 'captured image build received a malformed Git revision'

    local deadline dockerfile rerun runner='' target=''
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
            rerun='make provider/image/build'
            ;;
        runner)
            [[ $# -eq 2 ]] || fail \
                'runner captured image build requires RUNNER and TARGET'
            runner=$1
            target=$2
            deadline=6h
            dockerfile="models/$runner/runner/Dockerfile.runner"
            rerun="make runner/image/build RUNNER=$runner TARGET=$target"
            materialize_arguments+=("$runner" "$target")
            component_build_arguments=(--build-arg "RUNNER_TARGET=$target")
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

    local input_id
    status=0
    input_id="$(
        "$image_build_inputs" materialize \
            "${materialize_arguments[@]}" "$image_build_context"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot begin $component image build: committed $component inputs could not be captured. No Docker image build was started."
    [[ "$input_id" =~ ^sha256:[0-9a-f]{64}$ ]] || fail \
        "Cannot begin $component image build: input capture returned a malformed identity. No Docker image build was started."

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

    status=0
    run_bounded "$deadline" docker build --pull \
        --platform "$image_platform" \
        "${component_build_arguments[@]}" \
        --build-arg "SOURCE_REVISION=$revision" \
        --build-arg "IMAGE_INPUT_ID=$input_id" \
        --file "$image_build_context/$dockerfile" \
        --tag "$image_reference" \
        "$image_build_context" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot complete $component image build: Docker did not finish successfully within outer deadline $deadline for $image_reference." \
        'The inputs-tagged image or build cache may exist locally, but its final identity was not verified.' \
        "Rerun: $rerun"

    local image_id
    resolver_arguments=("$component" "$image_reference" "$input_id")
    if [[ "$component" == runner ]]; then
        resolver_arguments+=("$target")
    fi
    status=0
    image_id="$(
        "$image_identity_resolver" "${resolver_arguments[@]}"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        "Cannot confirm the completed $component image build: Docker reported success, but the content-selected tag did not yield its expected identity." \
        "The local tag may have changed: $image_reference"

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
    capture_clean_checkout_revision revision provider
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
    [[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
        fail 'selected RUNNER has an invalid name'
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail 'selected TARGET has an invalid name'
    local runner_root="$repo_root/models/$runner/runner"
    local target_root="$runner_root/targets/$target"
    local runner_input_check="$runner_root/check-inputs.sh"
    require_source_directory "$runner_root"
    require_source_directory "$target_root"
    require_source_executable "$runner_input_check"

    local proof_revision
    capture_clean_checkout_revision proof_revision runner
    local -r runner_input_check_deadline=10m
    local status=0
    # This proof is noninteractive. Default timeout process-group ownership is
    # intentional: its checksum and Compose children must share the deadline.
    timeout --signal=TERM --kill-after=30s -- "$runner_input_check_deadline" \
        "$runner_input_check" --target "$target" || status=$?
    case "$status" in
        0) ;;
        124) exit_external_failure 124 \
            "Cannot begin runner image build: the input check for RUNNER=$runner TARGET=$target did not complete (status 124, also used when outer deadline $runner_input_check_deadline expires). No Docker image build was started." ;;
        137) exit_external_failure 137 \
            "Cannot begin runner image build: the input check for RUNNER=$runner TARGET=$target was killed before completion. No Docker image build was started." ;;
        130|143) exit "$status" ;;
        *) exit_external_failure "$status" \
            "Cannot begin runner image build: the input check for RUNNER=$runner TARGET=$target did not complete successfully. No Docker image build was started." ;;
    esac

    # The runner-owned proof reads declarations beyond the image manifest. A
    # matching clean revision binds that broader proof to the captured inputs.
    local build_revision
    capture_clean_checkout_revision build_revision runner
    [[ "$build_revision" == "$proof_revision" ]] || fail \
        'Cannot begin runner image build: the checkout revision changed while the selected runner inputs were checked. No Docker image build was started.' \
        'Rerun the command from the current clean checkout.'
    build_captured_image \
        runner "$build_revision" "$image_platform" "$runner" "$target"
}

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

render_deployment_config() {
    local image_platform=${IMAGE_PLATFORM:-}
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] || fail \
        'Cannot render provider deployment config: IMAGE_PLATFORM must be supplied by make as OS/architecture.'
    require_source_executable "$image_build_inputs"
    require_source_executable "$local_image_reference"

    local deployment runner target
    resolve_initialized_deployment deployment || exit $?
    resolve_runner_inputs runner target 1 || exit $?

    local runner_root="$repo_root/models/$runner/runner"
    local shared_compose="$runner_root/serve.compose.yml"
    local target_compose="$runner_root/targets/$target/serve.compose.yml"
    local provider_config="$repo_root/config/deployments/$deployment/provider.toml"
    local signing_credential="$repo_root/secrets/deployments/$deployment/provider.signing.private.json"
    local interpreter_config="$repo_root/secrets/deployments/$deployment/openai-chat-completions.d"
    require_source_file "$shared_compose"
    require_source_file "$target_compose"
    require_source_file "$provider_compose"
    require_source_file "$provider_deployment_compose"
    [[ -f "$provider_config" && ! -L "$provider_config" ]] || fail \
        "Cannot render provider deployment config: deployment config is unavailable at $provider_config." \
        "Initialize or repair it with: make provider/deployment/init DEPLOYMENT=$deployment"
    require_source_file "$provider_config"
    [[ -f "$signing_credential" && ! -L "$signing_credential" ]] || fail \
        "Cannot render provider deployment config: provider credential is unavailable at $signing_credential." \
        "Install it with: make provider/credential/install DEPLOYMENT=$deployment"
    require_source_file "$signing_credential"
    [[ -d "$interpreter_config" && ! -L "$interpreter_config" ]] || fail \
        "Cannot render provider deployment config: interpreter endpoint directory is unavailable at $interpreter_config." \
        "Initialize it with: make provider/deployment/init DEPLOYMENT=$deployment"
    require_source_directory "$interpreter_config"

    local localhost=${PROVIDER_LOCALHOST:-0}
    local localhost_ca_certificate=''
    if [[ "$localhost" == 1 ]]; then
        require_source_file "$provider_localhost_compose"
        local localhost_ca_input=${LOCALHOST_CA_CERTIFICATE_INPUT:-}
        [[ "$localhost_ca_input" == /* ]] ||
            fail 'LOCALHOST_CA_CERTIFICATE must be an absolute path'
        [[ -f "$localhost_ca_input" && ! -L "$localhost_ca_input" ]] ||
            fail "expected a regular non-symlink localhost CA certificate: $localhost_ca_input"
        local ca_status=0
        localhost_ca_certificate="$(
            realpath -e -- "$localhost_ca_input"
        )" || ca_status=$?
        if (( ca_status == 130 || ca_status == 143 )); then
            exit "$ca_status"
        fi
        (( ca_status == 0 )) || fail \
            "Cannot render provider deployment config: the localhost CA certificate could not be resolved after selection: $localhost_ca_input" \
            'No runtime state was changed and no preview was published.'
    fi

    local revision status=0
    revision="$(git -C "$repo_root" rev-parse --verify HEAD)" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || fail \
        'Cannot render provider deployment config: Git could not identify the committed checkout revision.'
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail \
        'Cannot render provider deployment config: Git returned a malformed checkout revision.'

    local provider_input_id runner_input_id provider_image_ref runner_image_ref
    status=0
    provider_input_id="$(
        "$image_build_inputs" id provider "$revision" "$image_platform"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: committed provider inputs could not be identified.'
    status=0
    runner_input_id="$(
        "$image_build_inputs" id runner "$revision" "$image_platform" \
            "$runner" "$target"
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: committed runner inputs could not be identified.'
    provider_image_ref="$(
        "$local_image_reference" provider "$provider_input_id"
    )"
    runner_image_ref="$(
        "$local_image_reference" runner "$runner_input_id" "$runner" "$target"
    )"

    export IMAGE_PLATFORM="$image_platform"
    export RUNNER_IMAGE_REF="$runner_image_ref"
    local compose_variables
    status=0
    # The selected target overlay owns optional runtime inputs such as a GPU;
    # inspecting Compose's normalized variables avoids a target-name mapping.
    compose_variables="$(
        run_bounded 30s docker compose \
            --project-directory "$repo_root" \
            -f "$shared_compose" -f "$target_compose" \
            config --variables
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: Docker Compose could not inspect the selected runner inputs. No runtime state was changed and no preview was published.'
    local variable_name variable_required rest gpu_required=0
    read -r variable_name variable_required rest <<< "$compose_variables"
    [[ "$variable_name" == NAME && "$variable_required" == REQUIRED ]] ||
        fail 'Docker Compose returned an unrecognized variable inventory for the selected runner'
    while read -r variable_name variable_required rest; do
        if [[ "$variable_name" == GPU_DEVICE && "$variable_required" == true ]]; then
            gpu_required=1
        fi
    done <<< "${compose_variables#*$'\n'}"

    local gpu_device=''
    if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]]; then
        (( gpu_required == 1 )) ||
            fail 'GPU_DEVICE is not used by the selected runner target'
        gpu_device=${GPU_DEVICE_INPUT:-}
    elif (( gpu_required == 1 )); then
        local inventory candidate
        local -a gpu_choices=()
        if command -v nvidia-smi >/dev/null 2>&1; then
            local inventory_status=0
            inventory="$(
                run_bounded 10s nvidia-smi \
                    --query-gpu=uuid --format=csv,noheader 2>/dev/null
            )" || inventory_status=$?
            if (( inventory_status == 130 || inventory_status == 143 )); then
                exit "$inventory_status"
            fi
            (( inventory_status == 0 )) || inventory=''
            while IFS= read -r candidate; do
                [[ "$candidate" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
                    continue
                gpu_choices+=("$candidate")
            done <<< "$inventory"
        fi
        resolve_operator_input gpu_device GPU_DEVICE '' '' \
            "${gpu_choices[@]}" || exit $?
    fi
    if (( gpu_required == 1 )); then
        [[ "$gpu_device" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
            fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
        export GPU_DEVICE="$gpu_device"
    fi

    export PROVIDER_IMAGE_REF="$provider_image_ref"
    export PROVIDER_CONFIG_PATH="$provider_config"
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$signing_credential"
    export INTERPRETER_CONFIG_PATH="$interpreter_config"
    export PROVIDER_DEPLOYMENT="$deployment"
    export PROVIDER_STOP_GRACE_SECONDS="$provider_stop_grace_seconds"
    export PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS="$provider_maximum_shutdown_drain_seconds"
    export PROVIDER_STARTUP_WAIT_SECONDS="$provider_startup_wait_seconds"
    if [[ "$localhost" == 1 ]]; then
        export LOCALHOST_CA_CERTIFICATE_PATH="$localhost_ca_certificate"
    fi
    local -a compose_files=(
        -f "$shared_compose"
        -f "$target_compose"
        -f "$provider_compose"
        -f "$provider_deployment_compose"
    )
    if [[ "$localhost" == 1 ]]; then
        compose_files+=(-f "$provider_localhost_compose")
    fi

    local rendered_config
    status=0
    rendered_config="$(
        run_bounded 60s docker compose \
            -p "$deployment_project_prefix-$deployment" \
            --project-directory "$repo_root" \
            "${compose_files[@]}" config
    )" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: Docker Compose did not complete successfully. No runtime state was changed and no preview was published.'
    [[ -n "$rendered_config" ]] || fail \
        'Cannot render provider deployment config: Docker Compose returned an empty preview. No runtime state was changed.'
    printf '%s\n' "$rendered_config"
}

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
        "${destination%/*}/.provider.toml.tmp.XXXXXX" \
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

refresh_endpoint_example() {
    local source=$1 destination=$2
    if [[ -e "$destination" || -L "$destination" ]]; then
        [[ -f "$destination" && ! -L "$destination" ]] ||
            fail "deployment endpoint example is not a regular file: $destination"
        local comparison_status=0
        cmp -s -- "$source" "$destination" || comparison_status=$?
        if (( comparison_status == 130 || comparison_status == 143 )); then
            exit "$comparison_status"
        fi
        (( comparison_status != 0 )) || return 0
        (( comparison_status == 1 )) ||
            fail "cannot compare deployment endpoint example: $destination"
    fi

    create_initialization_stage \
        "${destination%/*}/.10-remote.toml.example.tmp.XXXXXX" \
        "cannot create a staged deployment endpoint example beside: $destination"
    if ! run_initialization_effect \
        install -m 0600 -- "$source" "$initialization_stage"; then
        fail "cannot stage deployment endpoint example: $destination"
    fi
    if ! run_initialization_effect \
        mv -fT -- "$initialization_stage" "$destination"; then
        fail "cannot refresh deployment endpoint example: $destination"
    fi
    initialization_stage=''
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

initialize_deployment() {
    local deployment
    resolve_operator_input deployment DEPLOYMENT \
        "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" || exit $?
    validate_deployment_name "$deployment" || exit $?

    local config_template="$repo_root/config/provider.toml.example"
    local endpoint_template="$repo_root/secrets/openai-chat-completions.d/10-remote.toml.example"
    require_source_file "$config_template"
    require_source_file "$endpoint_template"

    local config_parent="$repo_root/config/deployments"
    local secret_parent="$repo_root/secrets/deployments"
    local config_directory="$config_parent/$deployment"
    local secret_directory="$secret_parent/$deployment"
    local endpoint_directory="$secret_directory/openai-chat-completions.d"
    local provider_config="$config_directory/provider.toml"
    local endpoint_example="$endpoint_directory/10-remote.toml.example"

    # Detect every existing path and ownership conflict before the first write.
    preflight_directory "$repo_root/config" 'deployment config root' owner
    preflight_directory "$repo_root/secrets" 'deployment secret root' owner-write
    preflight_directory "$config_parent" 'deployment config parent' owner-write
    preflight_directory "$secret_parent" 'deployment secret parent' owner-write
    preflight_directory "$config_directory" 'deployment config path' owner-write
    preflight_directory "$secret_directory" 'deployment secret path' owner-write
    preflight_directory "$endpoint_directory" 'deployment endpoint path' owner-write
    preflight_destination_file "$provider_config" 'deployment config' owner
    preflight_destination_file \
        "$endpoint_example" 'deployment endpoint example' owner-write

    initialization_started=1
    trap finish_initialization EXIT
    ensure_directory "$config_parent" 0700 'deployment config parent' owner-write
    ensure_directory "$secret_parent" 0700 'deployment secret parent' owner-write
    ensure_directory "$config_directory" 0755 'deployment config path' owner-write
    ensure_directory "$secret_directory" 0700 'deployment secret path' owner-write
    ensure_directory "$endpoint_directory" 0700 'deployment endpoint path' owner-write
    publish_config_if_absent "$config_template" "$provider_config"
    normalize_file_control "$provider_config" 'deployment config'
    refresh_endpoint_example "$endpoint_template" "$endpoint_example"
    initialization_started=0
    trap - EXIT
    printf '%s\n' \
        "Deployment initialized: $deployment" \
        "  Edit: config/deployments/$deployment/provider.toml" \
        "  Add interpreter endpoint: secrets/deployments/$deployment/openai-chat-completions.d/*.toml" \
        "  Install API credential: make provider/credential/install DEPLOYMENT=$deployment" \
        "  Prepare access: make provider/secrets/prepare DEPLOYMENT=$deployment"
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
    acquire_deployment_lock "$project"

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

run_deployment_status() {
    local deployment
    resolve_observed_deployment deployment
    local project="$deployment_project_prefix-$deployment"
    local container_snapshot container_status=0
    container_snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$project" \
            --format 'service={{.Label "com.docker.compose.service"}}	oneoff={{.Label "com.docker.compose.oneoff"}}	deployment={{.Label "io.magnet.deployment"}}	id={{.ID}}	image={{.Image}}	inputs={{.Label "io.magnet.image.input-id"}}	revision={{.Label "org.opencontainers.image.revision"}}	target={{.Label "io.magnet.runner.target"}}	state={{.State}}	status={{.Status}}	checkout={{.Label "com.docker.compose.project.working_dir"}}'
    )" || container_status=$?
    (( container_status == 0 )) || exit_external_failure "$container_status" \
        "Cannot complete provider status: Docker could not inspect deployment project $project."

    local running_provider_id=''
    local provider_count=0 runner_count=0 oneoff_count=0
    local row service_field oneoff_field deployment_field id_field image_field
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
            [[ "$service_field" == service=provider || \
                "$service_field" == service=runner ]] ||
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
                service=runner)
                    ((runner_count += 1))
                    (( runner_count <= 1 )) ||
                        fail "Cannot complete provider status: project $project has multiple runner containers."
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
                python -P -m magnet_provider.provider_process status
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
    local service=$1 snapshot status=0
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
            "$service" >&2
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
            "$service" >&2
        return 0
    fi
    printf 'Potential %s containers:\n' "$service" >&2
    local candidate
    for candidate in "${candidates[@]}"; do
        IFS=$'\t' read -r candidate_deployment state container_id <<< "$candidate"
        printf '  DEPLOYMENT=%s state=%s container=%s\n' \
            "$candidate_deployment" "$state" "${container_id:0:12}" >&2
        printf '    make %s/logs DEPLOYMENT=%s\n' \
            "$service" "$candidate_deployment" >&2
    done
}

follow_deployment_logs() {
    local service=$1 deployment
    [[ "$service" == provider || "$service" == runner ]] ||
        fail "unknown provider deployment log service: $service"
    resolve_observed_deployment deployment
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
        "Cannot show $service logs: Docker could not inspect deployment project $project."

    local -a records=()
    [[ -z "$snapshot" ]] || mapfile -t records <<< "$snapshot"
    if ((${#records[@]} != 1)); then
        if ((${#records[@]} == 0)); then
            printf 'Cannot show %s logs: project %s has no %s container.\n' \
                "$service" "$project" "$service" >&2
        else
            printf 'Cannot show %s logs: project %s does not identify exactly one %s container.\n' \
                "$service" "$project" "$service" >&2
        fi
        suggest_log_candidates "$service"
        return 2
    fi

    local container_id checkout extra
    IFS=$'\t' read -r container_id checkout extra <<< "${records[0]}"
    [[ "$container_id" =~ ^[0-9a-f]{64}$ && -n "$checkout" && \
        -z "${extra:-}" ]] ||
        fail "Cannot show $service logs: Docker returned an unrecognized log-container record."
    [[ "$checkout" == "$repo_root" ]] ||
        fail "Cannot show $service logs: the selected container does not belong to this checkout."

    printf 'Following %s logs: DEPLOYMENT=%s container=%s\n' \
        "$service" "$deployment" "${container_id:0:12}" >&2
    if [[ "$service" == provider ]]; then
        printf '%s\n' \
            'Provider INFO logging is event-driven; healthy idle polling is intentionally silent.' \
            'No following lines means this container has no retained or new provider events.' >&2
    fi
    printf '%s\n' 'Press Ctrl-C to stop following.' >&2
    exec docker logs --follow --timestamps --tail 200 "$container_id"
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
    config) render_deployment_config ;;
    down) run_deployment_down ;;
    init) initialize_deployment ;;
    list) list_deployments ;;
    provider-build) build_provider_image ;;
    provider-logs) follow_deployment_logs provider ;;
    runner-build) build_runner_image ;;
    runner-logs) follow_deployment_logs runner ;;
    status) run_deployment_status ;;
esac
