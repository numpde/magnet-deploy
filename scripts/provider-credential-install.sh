#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Install one API-issued private credential into one named deployment. The
# production parser remains the identity/key authority; this host adapter owns
# only source discovery, operator choice, and atomic local publication.

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly operator_input="$repo_root/scripts/operator-input.sh"
readonly secret_access="$repo_root/scripts/provider-secret-access.sh"
for library in "$operator_input" "$secret_access"; do
    [[ -f "$library" && ! -L "$library" ]] ||
        fail "expected a regular non-symlink operator library: $library"
done
# shellcheck source=scripts/operator-input.sh
source "$operator_input"
# shellcheck source=scripts/provider-secret-access.sh
source "$secret_access"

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

profile=''
if [[ "${PROFILE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    profile=${PROFILE_INPUT:-}
fi
provider_ref=''
if [[ "${PROVIDER_REF_INPUT_ORIGIN:-}" == 'command line' ]]; then
    provider_ref=${PROVIDER_REF_INPUT:-}
fi
credential_ref=''
if [[ "${CREDENTIAL_REF_INPUT_ORIGIN:-}" == 'command line' ]]; then
    credential_ref=${CREDENTIAL_REF_INPUT:-}
fi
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
command -v getfacl >/dev/null || fail 'getfacl is required; install the acl package'
command -v setfacl >/dev/null || fail 'setfacl is required; install the acl package'
secret_lock_fd=''
provider_secret_lock_directory "$destination_directory" secret_lock_fd ||
    fail "provider secret operation is busy: $deployment"
readonly secret_lock_fd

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
    "$image_build_inputs" id provider "$revision" "$image_platform"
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
        'Build it first with: make provider/image/build' ;;
esac
readonly parser_image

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
    local path=$1 identity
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
    local identity_without_tabs parsed_profile parsed_provider parsed_credential
    identity_without_tabs=${identity//$'\t'/}
    (( ${#identity} - ${#identity_without_tabs} == 2 )) ||
        fail 'credential parser returned an invalid three-field identity record'
    IFS=$'\t' read -r parsed_profile parsed_provider parsed_credential <<< "$identity"
    [[ -n "$parsed_profile" && -n "$parsed_provider" && \
        -n "$parsed_credential" && "$identity" != *$'\n'* ]] ||
        fail 'credential parser returned an invalid three-field identity record'
    for field in "$parsed_profile" "$parsed_provider" "$parsed_credential"; do
        [[ ${#field} -le 128 && "$field" != *[[:cntrl:]]* ]] ||
            fail 'credential parser returned an unsafe identity field'
    done
    printf '%s\n' "$identity"
}

declare -a candidate_paths=() candidate_profiles=() candidate_providers=()
declare -a candidate_credentials=()
declare -A identity_sources=()
inspected_candidates=0
candidate_inventory="$(
    find -P "$credential_root" -mindepth 3 -maxdepth 3 -type f \
        -path '*/starter-provider-api-credentials/provider-*.signing.private.json' \
        -print | sort
)" || fail "Cannot inspect provider credentials under $credential_root."
while IFS= read -r candidate; do
    [[ -n "$candidate" ]] || continue
    relative=${candidate#"$credential_root"/}
    candidate_profile=${relative%%/*}
    [[ "$candidate_profile" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || continue
    [[ -z "$profile" || "$candidate_profile" == "$profile" ]] || continue
    ((inspected_candidates += 1))
    (( inspected_candidates <= 32 )) || fail \
        'More than 32 provider credential candidates match the selected profile.' \
        'Remove obsolete starter artifacts or choose a narrower NMR API checkout.'
    identity="$(inspect_credential "$candidate")"
    IFS=$'\t' read -r parsed_profile parsed_provider parsed_credential <<< "$identity"
    [[ "$parsed_profile" == "$candidate_profile" ]] || fail \
        "Credential profile $parsed_profile does not match source directory $candidate_profile: $candidate"
    [[ -z "$provider_ref" || "$parsed_provider" == "$provider_ref" ]] || continue
    [[ -z "$credential_ref" || "$parsed_credential" == "$credential_ref" ]] || continue
    if [[ -v "identity_sources[$identity]" ]]; then
        if cmp -s -- "$candidate" "${identity_sources[$identity]}"; then
            continue
        fi
        fail \
            "Multiple API credential artifacts claim the same identity: $parsed_credential" \
            'Retire the obsolete starter artifact before installing either file.'
    fi
    identity_sources[$identity]=$candidate
    candidate_paths+=("$candidate")
    candidate_profiles+=("$parsed_profile")
    candidate_providers+=("$parsed_provider")
    candidate_credentials+=("$parsed_credential")
done <<< "$candidate_inventory"

if (( ${#candidate_paths[@]} == 0 )); then
    fail \
        "No compatible provider credential was found under $credential_root." \
        'Create the API-owned starter credentials or correct PROFILE, PROVIDER_REF, or CREDENTIAL_REF, then retry.'
fi
selected=0
if (( ${#candidate_paths[@]} > 1 )); then
    choices=()
    for index in "${!candidate_paths[@]}"; do
        choices+=("${candidate_profiles[index]} ${candidate_providers[index]} ${candidate_credentials[index]}")
    done
    selected_choice=''
    if ! { exec {tty_fd}<>/dev/tty; } 2>/dev/null; then
        printf '%s\n' \
            'More than one compatible provider credential remains.' \
            'Rerun interactively, or narrow the selection with PROFILE, PROVIDER_REF, and CREDENTIAL_REF:' >&2
        printf '  %s\n' "${choices[@]}" >&2
        exit 2
    fi
    selected_choice="$(
        read_operator_choice CREDENTIAL "$tty_fd" "${choices[@]}"
    )" || {
        status=$?
        exec {tty_fd}>&-
        exit "$status"
    }
    exec {tty_fd}>&-
    matches=0
    for index in "${!choices[@]}"; do
        [[ "${choices[index]}" == "$selected_choice" ]] || continue
        selected=$index
        ((matches += 1))
    done
    (( matches == 1 )) || fail \
        'Credential selection is ambiguous; rerun with PROFILE and PROVIDER_REF.'
fi

selected_source=${candidate_paths[selected]}
selected_identity="${candidate_profiles[selected]}"$'\t'"${candidate_providers[selected]}"$'\t'"${candidate_credentials[selected]}"
stage="$(mktemp "$destination_directory/.provider.signing.private.json.tmp.XXXXXX")"
cleanup_stage() { rm -f -- "$stage"; }
trap cleanup_stage EXIT
chmod 0600 "$stage"
cp -- "$selected_source" "$stage"
chmod 0600 "$stage"
[[ "$(inspect_credential "$stage")" == "$selected_identity" ]] ||
    fail 'Credential source changed while it was being staged; no deployment credential was changed.'

if [[ -e "$destination" || -L "$destination" ]]; then
    [[ -f "$destination" && ! -L "$destination" ]] ||
        fail "installed credential is not a regular non-symlink file: $destination"
    if cmp -s -- "$stage" "$destination"; then
        provider_secret_apply_file_acl "$destination" || fail \
            'The credential is installed, but provider read access could not be prepared.' \
            "Rerun: make provider/secrets/prepare DEPLOYMENT=$deployment"
        printf 'Provider credential already installed for DEPLOYMENT=%s: profile=%s provider=%s credential=%s.\n' \
            "$deployment" "${candidate_profiles[selected]}" \
            "${candidate_providers[selected]}" "${candidate_credentials[selected]}"
        exit 0
    fi
    if (( ! replace )); then
        if ! { exec {tty_fd}<>/dev/tty; } 2>/dev/null; then
            fail \
                "DEPLOYMENT=$deployment already has a different signing credential." \
                'Rerun with REPLACE=1 only after confirming the API authority accepts the replacement identity.'
        fi
        printf '%s\n' \
            "Replace the local credential for DEPLOYMENT=$deployment with ${candidate_credentials[selected]} (${candidate_providers[selected]})?" \
            'This does not rotate or import API authority. Type replace to continue: ' >&"$tty_fd"
        IFS= read -r confirmation <&"$tty_fd" || confirmation=''
        exec {tty_fd}>&-
        [[ "$confirmation" == replace ]] || fail 'provider credential replacement cancelled'
    fi
fi

require_unchanged_checkout
provider_secret_apply_file_acl "$stage" || fail \
    'Cannot prepare provider read access on the staged credential.' \
    'No deployment credential was changed.'
mv -fT -- "$stage" "$destination"
trap - EXIT
if ! provider_secret_has_acl "$destination" "$provider_secret_file_acl"; then
    fail \
        'The provider credential was installed, but its prepared access policy could not be verified.' \
        "Rerun: make provider/secrets/prepare DEPLOYMENT=$deployment"
fi
printf 'Installed provider credential for DEPLOYMENT=%s: profile=%s provider=%s credential=%s\n' \
    "$deployment" "${candidate_profiles[selected]}" \
    "${candidate_providers[selected]}" "${candidate_credentials[selected]}"
