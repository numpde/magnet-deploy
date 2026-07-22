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
    "$action" == runner-build || "$action" == runner-check || \
    "$action" == config ]] ||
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
    runner-check)
        reject_command_line_input DEPLOYMENT "${DEPLOYMENT_INPUT_ORIGIN:-}"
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
        *) fail "unknown clean-checkout capture purpose: $purpose" ;;
    esac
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
runner_check_cleanup_required=0
runner_check_assertions_passed=0

run_runner_check_compose() {
    local deadline=$1
    shift
    run_bounded "$deadline" docker compose \
        -p "$runner_check_project" \
        --project-directory "$repo_root" \
        -f "$runner_check_snapshot" "$@"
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
        run_runner_check_compose 60s logs --no-color --tail 80 runner >&2 ||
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
    local runner_image_ref exact_runner_image
    runner_image_ref="$(
        "$local_image_reference" runner "$runner_input_id" "$runner" "$target"
    )"
    status=0
    exact_runner_image="$(
        "$image_identity_resolver" runner "$runner_image_ref" \
            "$runner_input_id" "$target"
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
    export RUNNER_IMAGE_REF="$exact_runner_image"
    export RUNNER_CHECK_IMAGE_REF="$exact_probe_image"
    local gpu_device=''
    status=0
    resolve_runner_gpu_device gpu_device "$shared_compose" "$target_compose" \
        "${GPU_DEVICE_INPUT_ORIGIN:-}" "${GPU_DEVICE_INPUT:-}" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot begin runner proof: Docker Compose could not inspect the selected runner inputs.' \
        'No disposable runner service was started.'
    if [[ -n "$gpu_device" ]]; then
        export GPU_DEVICE="$gpu_device"
    fi

    local checkout_key lock_key identity_record
    identity_record="$(printf '%s' "$repo_root" | sha256sum)"
    [[ "$identity_record" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]-$ ]] ||
        fail 'Cannot begin runner proof: sha256sum returned a malformed checkout identity.'
    checkout_key=${BASH_REMATCH[1]:0:12}
    identity_record="$(printf '%s/%s' "$runner" "$target" | sha256sum)"
    [[ "$identity_record" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]-$ ]] ||
        fail 'Cannot begin runner proof: sha256sum returned a malformed runner identity.'
    lock_key=${BASH_REMATCH[1]:0:12}
    runner_check_project="magnet-deploy-$checkout_key-runner-$lock_key-check"
    # The project includes the checkout for cleanup isolation. The lock omits
    # it deliberately so two checkouts cannot exercise one runner target at
    # the same time.
    acquire_runtime_lock \
        "magnet-deploy-runner-$lock_key-check" \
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
    printf '%s\n' "$rendered_compose" > "$runner_check_snapshot" || fail \
        'Cannot begin runner proof: the private Compose snapshot could not be written.' \
        'No disposable runner service was started.'

    local confirmed_revision
    capture_clean_checkout_revision confirmed_revision runner-proof
    [[ "$confirmed_revision" == "$checked_revision" ]] || fail \
        'Cannot begin runner proof: the checkout revision changed after the selected composition was rendered.' \
        'No disposable runner service was started.' \
        'Rerun the command from the current clean checkout.'

    # A failed Compose call may have partially committed, so cleanup ownership
    # begins before the first requested mutation rather than after success.
    runner_check_cleanup_required=1
    run_runner_check_compose 2m down --volumes --remove-orphans
    run_runner_check_compose 3m up -d --no-build --pull never runner
    local runner_container
    runner_container="$(run_runner_check_compose 60s ps -q runner)"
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

resolve_runner_gpu_device() {
    local -n resolve_runner_gpu_device_output=$1
    local shared_compose=$2 target_compose=$3
    local input_origin=$4 input_value=$5
    local compose_variables status=0
    # The target overlay declares whether GPU selection is part of this
    # runtime. Reading Compose's normalized inputs keeps target names out of
    # the operator policy.
    compose_variables="$(
        run_bounded 30s docker compose \
            --project-directory "$repo_root" \
            -f "$shared_compose" -f "$target_compose" \
            config --variables
    )" || status=$?
    if (( status == 130 || status == 143 )); then
        exit "$status"
    fi
    (( status == 0 )) || return "$status"

    local variable_name variable_required rest gpu_required=0
    read -r variable_name variable_required rest <<< "$compose_variables"
    [[ "$variable_name" == NAME && "$variable_required" == REQUIRED ]] ||
        fail 'Docker Compose returned an unrecognized variable inventory for the selected runner'
    while read -r variable_name variable_required rest; do
        if [[ "$variable_name" == GPU_DEVICE && "$variable_required" == true ]]; then
            gpu_required=1
        fi
    done <<< "${compose_variables#*$'\n'}"

    local selected_gpu_device=''
    if [[ "$input_origin" == 'command line' ]]; then
        (( gpu_required == 1 )) ||
            fail 'GPU_DEVICE is not used by the selected runner target'
        selected_gpu_device=$input_value
    elif (( gpu_required == 1 )); then
        local inventory candidate inventory_status=0
        local -a gpu_choices=()
        # Host enumeration is only an operator convenience. An ordinary probe
        # failure falls back to manual entry; cancellation still aborts.
        if command -v nvidia-smi >/dev/null 2>&1; then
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
        resolve_operator_input selected_gpu_device GPU_DEVICE '' '' \
            "${gpu_choices[@]}" || exit $?
    fi
    if (( gpu_required == 1 )); then
        [[ "$selected_gpu_device" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
            fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
    fi
    resolve_runner_gpu_device_output=$selected_gpu_device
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
    local gpu_device=''
    status=0
    resolve_runner_gpu_device gpu_device "$shared_compose" "$target_compose" \
        "${GPU_DEVICE_INPUT_ORIGIN:-}" "${GPU_DEVICE_INPUT:-}" || status=$?
    (( status == 0 )) || exit_external_failure "$status" \
        'Cannot render provider deployment config: Docker Compose could not inspect the selected runner inputs. No runtime state was changed and no preview was published.'
    if [[ -n "$gpu_device" ]]; then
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
    runner-check) run_runner_check ;;
    runner-logs) follow_deployment_logs runner ;;
    status) run_deployment_status ;;
esac
