#!/usr/bin/env bash
set -euo pipefail

# Build and activate one saved deployment while forwarding the parent Make
# operation's selected local Engine endpoint to both existing targets.
readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
source "$repo_root/scripts/operator-input.sh"
source "$repo_root/scripts/provider-product-admission.sh"
source "$repo_root/scripts/image-operation-lock.sh"

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

readonly docker_endpoint=${MAGNET_DOCKER_ENDPOINT:-}
endpoint_path=${docker_endpoint#unix://}
[[ "$docker_endpoint" == unix://* && "$endpoint_path" == /* && \
    ${#docker_endpoint} -le 4096 && \
    "$docker_endpoint" != *[[:cntrl:]]* ]] || fail \
    'Cannot update a provider deployment: Make did not provide one selected local Docker context endpoint.' \
    'Run this operation through make provider/deployment/update DOCKER_CONTEXT=<local-context-name>.'

deployment=''
declare -a deployment_choices=()
if [[ "${DEPLOYMENT_INPUT_ORIGIN:-undefined}" != 'command line' ]]; then
    inventory="$(list_initialized_deployments "$repo_root")" || exit $?
    if [[ -n "$inventory" ]]; then
        mapfile -t deployment_choices <<< "$inventory"
    else
        operator_input_error \
            'Cannot update a provider deployment: no initialized deployment is available to select.' \
            'Run: make provider/deployment/init DEPLOYMENT=<name>'
        exit 2
    fi
fi
resolve_operator_input deployment DEPLOYMENT \
    "${DEPLOYMENT_INPUT_ORIGIN:-undefined}" "${DEPLOYMENT_INPUT:-}" \
    "${deployment_choices[@]}" || exit $?
validate_deployment_name "$deployment" || exit $?
require_initialized_deployment "$repo_root" "$deployment" || exit $?

# The saved target selection is the product authority shared with deployment/up.
product="$(read_deployment_product "$repo_root" "$deployment")" || exit $?
printf 'Updating deployment %s with its saved product %s.\n' "$deployment" "$product"

make_arguments=(--no-print-directory "MAGNET_DOCKER_ENDPOINT=$docker_endpoint")
if [[ "${WHEELHOUSE_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then
    [[ -n "${WHEELHOUSE_INPUT:-}" ]] || fail \
        'Cannot update a provider deployment: WHEELHOUSE was supplied without a directory path.'
    make_arguments+=("WHEELHOUSE=$WHEELHOUSE_INPUT")
fi

# This shell wrapper is not a recursive Make recipe, so the parent may close
# its jobserver descriptors before this process starts. Do not pass stale
# command-line variables or jobserver flags to child Make processes; each
# child runs one existing target serially with only the declared inputs below.

hold_image_operation_lock "$repo_root"
export IMAGE_OPERATION_HANDOFF_FD="$image_operation_lock_fd"
status=0
command env MAKEFLAGS= MAKEOVERRIDES= make \
    "${make_arguments[@]}" "PRODUCT=$product" provider/image/build || status=$?
case "$status" in
    0) ;;
    130|143)
        printf 'Provider update interrupted during the image build; deployment/up was not run.\n' >&2
        exit "$status"
        ;;
    *)
        printf 'Cannot update deployment %s: the provider image build failed (status %s), so deployment/up was not run.\n' \
            "$deployment" "$status" >&2
        exit "$status"
        ;;
esac

command env MAKEFLAGS= MAKEOVERRIDES= make --no-print-directory \
    "MAGNET_DOCKER_ENDPOINT=$docker_endpoint" \
    "DEPLOYMENT=$deployment" provider/deployment/up
exec {image_operation_lock_fd}<&-
unset IMAGE_OPERATION_HANDOFF_FD
retire_images_after_build "$repo_root" 'The deployment was updated'
