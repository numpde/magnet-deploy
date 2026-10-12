#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Install one API-issued private credential into one named deployment. The
# production parser remains the identity/key authority; this host adapter owns
# only deployment selection and atomic local publication.

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly operator_input="$repo_root/scripts/operator-input.sh"
readonly secret_access="$repo_root/scripts/provider-secret-access.sh"
readonly product_admission="$repo_root/scripts/provider-product-admission.sh"
for library in "$operator_input" "$secret_access" "$product_admission"; do
    [[ -f "$library" && ! -L "$library" ]] ||
        fail "expected a regular non-symlink operator library: $library"
done
# shellcheck source=scripts/operator-input.sh
source "$operator_input"
# shellcheck source=scripts/provider-secret-access.sh
source "$secret_access"
# shellcheck source=scripts/provider-product-admission.sh
source "$product_admission"

deployment_inventory="$(list_initialized_deployments "$repo_root")" || exit $?
deployment_choices=()
[[ -z "$deployment_inventory" ]] ||
    mapfile -t deployment_choices <<< "$deployment_inventory"
if ((${#deployment_choices[@]} == 0)) && \
    [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" != 'command line' ]]; then
    fail \
        'No provider deployment is initialized.' \
        'Run: make provider/deployment/init DEPLOYMENT=<name>'
fi
deployment=''
resolve_operator_input deployment DEPLOYMENT \
    "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" \
    "${deployment_choices[@]}" || exit $?
require_initialized_deployment "$repo_root" "$deployment" || exit $?
readonly provider_config="$repo_root/config/deployments/$deployment/provider.toml"
readonly deployment_targets="$repo_root/config/deployments/$deployment/deployment.toml"
replace=0
if [[ "${REPLACE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    [[ "${REPLACE_INPUT:-}" == 1 ]] || fail 'REPLACE must be 1 when supplied'
    replace=1
fi

nmr_api_dir=${HOME:?HOME must identify the operator account}/repos/nmr-api-v1
if [[ "${NMR_API_V1_DIR_INPUT_ORIGIN:-}" == 'command line' ]]; then
    nmr_api_dir=${NMR_API_V1_DIR_INPUT:-}
fi
[[ "$nmr_api_dir" == /* ]] || fail 'NMR_API_V1_DIR must be an absolute path'
[[ -d "$nmr_api_dir" && ! -L "$nmr_api_dir" ]] ||
    fail "NMR_API_V1_DIR is not a regular checkout directory: $nmr_api_dir"
nmr_api_dir="$(realpath -e -- "$nmr_api_dir")"
readonly credential_root="$nmr_api_dir/secrets"
[[ -d "$credential_root" && ! -L "$credential_root" ]] ||
    fail "NMR API credential root is unavailable: $credential_root"

readonly destination_directory="$repo_root/secrets/deployments/$deployment"
readonly destination="$destination_directory/provider.signing.private.json"
[[ -d "$destination_directory" && ! -L "$destination_directory" ]] ||
    fail \
        "deployment secret directory is unavailable: $destination_directory" \
        "Rerun: make provider/deployment/init DEPLOYMENT=$deployment" \
        'If initialization reports a conflicting path, reconcile that path first.'
[[ "$(realpath -e -- "$destination_directory")" == "$destination_directory" ]] ||
    fail "deployment secret directory escapes the repository: $destination_directory"
readonly operator_uid="$(id -u)"
readonly operator_gid="$(id -g)"
if [[ "$operator_uid" == 0 ]]; then
    provider_secret_checkout_is_root_protected "$repo_root" ||
        fail 'root installation requires a root-owned checkout path with no non-owner write access'
    provider_secret_root_protected_directory "$destination_directory" ||
        fail "root installation requires a protected root:root-owned destination: $destination_directory"
else
    [[ "$(stat -Lc '%u' -- "$destination_directory")" == "$operator_uid" ]] ||
        fail "operator does not own deployment secret directory: $destination_directory"
fi
secret_lock_fd=''
provider_secret_lock_directory "$destination_directory" secret_lock_fd ||
    fail "provider secret operation is busy: $deployment"
readonly secret_lock_fd

stage='' targets_snapshot=''
cleanup_stage() {
    rm -f -- "$stage" "$targets_snapshot"
}
trap cleanup_stage EXIT
# Parse and hash the same private bytes: targets are ignored operator state,
# and a clean Git revision cannot bind the chosen product to those bytes.
[[ -f "$deployment_targets" && ! -L "$deployment_targets" && \
    "$(realpath -e -- "$deployment_targets")" == "$deployment_targets" ]] ||
    fail 'Cannot install a provider credential: deployment.toml is not a regular non-symlink file. No deployment credential was changed.'
targets_snapshot="$(mktemp "$destination_directory/.provider.targets.tmp.XXXXXX")"
cp -- "$deployment_targets" "$targets_snapshot"
targets_digest="$(sha256sum < "$targets_snapshot")" ||
    fail 'Cannot inspect deployment target selection: SHA-256 calculation failed. No deployment credential was changed.'
readonly targets_digest
provider_product_id="$(read_provider_product_targets "$repo_root" "$targets_snapshot")" || exit $?
readonly provider_product_id

require_owner_only_credential() {
    [[ "$(stat -Lc '%u %a' -- "$1")" == "$operator_uid 600" ]] ||
        fail 'installed provider credential must be operator-owned mode 0600'
}

if ! checkout_status="$(git -C "$repo_root" status --porcelain=v1 --untracked-files=all)"; then
    fail 'Cannot inspect the Magnet checkout before credential validation.'
fi
[[ -z "$checkout_status" ]] || fail \
    'Cannot install a provider credential with an uncommitted Magnet checkout.' \
    'Commit or stash source changes so the selected provider image matches this checkout.'
readonly revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
readonly image_platform="${IMAGE_PLATFORM:-}"
[[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] ||
    fail 'IMAGE_PLATFORM must be supplied by make'
readonly image_build_inputs="$repo_root/scripts/image-build-inputs.sh"
readonly image_identity_resolver="$repo_root/scripts/resolve-image-identity.sh"
readonly local_image_reference="$repo_root/scripts/local-image-reference.sh"
provider_input_id="$(
    "$image_build_inputs" id provider "$revision" "$image_platform" "$provider_product_id"
)"
provider_image_ref="$(
    "$local_image_reference" provider "$provider_input_id"
)"
parser_status=0
parser_image="$(
    "$image_identity_resolver" provider "$provider_image_ref" "$provider_input_id"
)" || parser_status=$?
case "$parser_status" in
    0) ;;
    124|137)
        printf '%s\n' \
            'Provider image inspection did not complete; no deployment credential was changed.' >&2
        exit "$parser_status"
        ;;
    130|143) exit "$parser_status" ;;
    *) fail \
        'Cannot select the current provider image for credential validation.' \
        "Build it first with: make provider/image/build PRODUCT=$provider_product_id" ;;
esac
readonly parser_image

require_safe_identity_record() {
    local identity=$1 source=$2 identity_without_tabs
    local parsed_profile parsed_provider parsed_credential
    identity_without_tabs=${identity//$'\t'/}
    (( ${#identity} - ${#identity_without_tabs} == 2 )) ||
        fail "$source returned an invalid three-field identity record"
    IFS=$'\t' read -r parsed_profile parsed_provider parsed_credential <<< "$identity"
    [[ -n "$parsed_profile" && -n "$parsed_provider" && \
        -n "$parsed_credential" && "$identity" != *$'\n'* ]] ||
        fail "$source returned an invalid three-field identity record"
    for field in "$parsed_profile" "$parsed_provider" "$parsed_credential"; do
        [[ ${#field} -le 128 && "$field" != *[[:cntrl:]]* ]] ||
            fail "$source returned an unsafe identity field"
    done
}

inspect_provider_config() {
    local identity inspection_status
    [[ -f "$provider_config" && ! -L "$provider_config" ]] ||
        fail "provider configuration is not a regular non-symlink file: $provider_config"
    set +e
    identity="$(
        timeout --foreground --kill-after=5s 30s docker run --rm \
            --network none --read-only --user "$operator_uid:$operator_gid" \
            --cap-drop ALL --security-opt no-new-privileges:true \
            --pids-limit 32 --memory 128m --memory-swap 128m \
            --tmpfs /tmp:size=8m,mode=1777,noexec,nosuid,nodev \
            --env PYTHONDONTWRITEBYTECODE=1 \
            --volume "$provider_config:/provider.toml:ro" \
            --entrypoint magnet-provider-product "$parser_image" \
            inspect-config-identity /provider.toml
    )"
    inspection_status=$?
    set -e
    case "$inspection_status" in
        0) ;;
        2) fail \
            "Provider rejected deployment configuration: $provider_config" \
            'No deployment credential was changed.' ;;
        *) fail \
            "Provider configuration parser runtime failed with status $inspection_status." \
            'No deployment credential was changed.' ;;
    esac
    require_safe_identity_record "$identity" 'provider configuration parser'
    printf '%s\n' "$identity"
}

require_unchanged_checkout() {
    local observed_revision observed_status
    observed_revision="$(git -C "$repo_root" rev-parse --verify HEAD)" ||
        fail 'Cannot re-inspect the Magnet revision before credential publication.'
    observed_status="$(git -C "$repo_root" status --porcelain=v1 --untracked-files=all)" ||
        fail 'Cannot re-inspect the Magnet checkout before credential publication.'
    [[ "$observed_revision" == "$revision" && -z "$observed_status" ]] || fail \
        'The Magnet checkout changed during credential inspection.' \
        'No deployment credential was changed; rerun from the current clean checkout.'
}

inspect_credential() {
    local path=$1 identity inspection_status
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "credential candidate is not a regular non-symlink file: $path"
    [[ "$path" != *:* && "$path" != *$'\n'* ]] ||
        fail "credential candidate path contains unsupported characters: $path"
    set +e
    identity="$(
        timeout --foreground --kill-after=5s 30s docker run --rm \
            --network none --read-only --user "$operator_uid:$operator_gid" \
            --cap-drop ALL --security-opt no-new-privileges:true \
            --pids-limit 32 --memory 128m --memory-swap 128m \
            --tmpfs /tmp:size=8m,mode=1777,noexec,nosuid,nodev \
            --env PYTHONDONTWRITEBYTECODE=1 \
            --volume "$repo_root/scripts/inspect-provider-credential.py:/inspect.py:ro" \
            --volume "$path:/credential:ro" \
            --entrypoint python "$parser_image" \
            -P /inspect.py
    )"
    inspection_status=$?
    set -e
    case "$inspection_status" in
        0) ;;
        2) fail "Provider rejected credential candidate: $path" 'No deployment credential was changed.' ;;
        *) fail \
            "Credential parser runtime failed with status $inspection_status while inspecting: $path" \
            'No deployment credential was changed.' ;;
    esac
    require_safe_identity_record "$identity" 'credential parser'
    printf '%s\n' "$identity"
}

configured_identity="$(inspect_provider_config)"
IFS=$'\t' read -r profile provider_ref credential_ref <<< "$configured_identity"
provider_id=${provider_ref#provider:}
selected_source="$credential_root/$profile/providers/$provider_id/signing.private.json"
canonical_selected_source="$(realpath -e -- "$selected_source")" ||
    fail "API-issued credential is unavailable: $selected_source"
[[ "$canonical_selected_source" == "$selected_source" ]] || fail \
    "API-issued credential path contains a symlink: $selected_source"
selected_identity="$(inspect_credential "$selected_source")"
[[ "$selected_identity" == "$configured_identity" ]] || fail \
    'API-issued credential identity does not match deployment provider.toml.' \
    'No deployment credential was changed.'
stage="$(mktemp "$destination_directory/.provider.signing.private.json.tmp.XXXXXX")"
chmod 0600 "$stage"
cp -- "$selected_source" "$stage"
chmod 0600 "$stage"
[[ "$(inspect_credential "$stage")" == "$selected_identity" ]] ||
    fail 'Credential source changed while it was being staged; no deployment credential was changed.'

if [[ -e "$destination" || -L "$destination" ]]; then
    [[ -f "$destination" && ! -L "$destination" ]] ||
        fail "installed credential is not a regular non-symlink file: $destination"
    require_owner_only_credential "$destination"
    if cmp -s -- "$stage" "$destination"; then
        printf 'Provider credential already installed for DEPLOYMENT=%s: profile=%s provider=%s credential=%s.\n' \
            "$deployment" "$profile" "$provider_ref" "$credential_ref"
        exit 0
    fi
    if (( ! replace )); then
        if ! { exec {tty_fd}<>/dev/tty; } 2>/dev/null; then
            fail \
                "DEPLOYMENT=$deployment already has a different signing credential." \
                'Rerun with REPLACE=1 only after confirming the API authority accepts the replacement identity.'
        fi
        printf '%s\n' \
            "Replace the local credential for DEPLOYMENT=$deployment with $credential_ref ($provider_ref)?" \
            'This does not rotate or import API authority. Type replace to continue: ' >&"$tty_fd"
        IFS= read -r confirmation <&"$tty_fd" || confirmation=''
        exec {tty_fd}>&-
        [[ "$confirmation" == replace ]] || fail 'provider credential replacement cancelled'
    fi
fi

require_unchanged_checkout
[[ "$(inspect_provider_config)" == "$configured_identity" ]] || fail \
    'Deployment provider.toml changed during credential inspection.' \
    'No deployment credential was changed; rerun with the current configuration.'
[[ -f "$deployment_targets" && ! -L "$deployment_targets" ]] || fail \
    'Deployment target selection is no longer a regular non-symlink file.' \
    'No deployment credential was changed; restore the saved selection before retrying.'
observed_targets_digest="$(sha256sum < "$deployment_targets")" || fail \
    'Cannot confirm deployment target selection: SHA-256 calculation failed. No deployment credential was changed.'
[[ "$observed_targets_digest" == "$targets_digest" ]] || fail \
    'Deployment target selection changed during credential inspection.' \
    'No deployment credential was changed; rerun with the current target selection.'
mv -fT -- "$stage" "$destination"
require_owner_only_credential "$destination"
printf 'Installed provider credential for DEPLOYMENT=%s: profile=%s provider=%s credential=%s\n' \
    "$deployment" "$profile" "$provider_ref" "$credential_ref"
