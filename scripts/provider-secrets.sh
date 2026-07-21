#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Prepare least-privilege provider access to one initialized deployment's
# existing secrets without creating or changing secret contents.

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly secret_access="$repo_root/scripts/provider-secret-access.sh"
[[ -f "$secret_access" && ! -L "$secret_access" ]] || {
    printf '%s\n' "expected a regular non-symlink secret access library: $secret_access" >&2
    exit 2
}
# shellcheck source=scripts/provider-secret-access.sh
source "$secret_access"
readonly operator_input="$repo_root/scripts/operator-input.sh"
[[ -f "$operator_input" && ! -L "$operator_input" ]] || {
    printf '%s\n' "expected a regular non-symlink operator input library: $operator_input" >&2
    exit 2
}
# shellcheck source=scripts/operator-input.sh
source "$operator_input"
deployment_inventory="$(list_initialized_deployments "$repo_root")" || exit $?
deployment_choices=()
[[ -z "$deployment_inventory" ]] || mapfile -t deployment_choices <<< "$deployment_inventory"
if ((${#deployment_choices[@]} == 0)) && \
    [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" != 'command line' ]]; then
    printf '%s\n' \
        'No provider deployment is initialized.' \
        'Run: make provider/deployment/init DEPLOYMENT=<name>' >&2
    exit 2
fi
deployment=''
resolve_operator_input deployment DEPLOYMENT \
    "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" \
    "${deployment_choices[@]}" || exit $?
require_initialized_deployment "$repo_root" "$deployment" || exit $?
readonly deployment
readonly secrets_root="$repo_root/secrets/deployments/$deployment"
readonly signing_secret="$secrets_root/provider.signing.private.json"
readonly interpreter_secrets="$secrets_root/openai-chat-completions.d"
readonly operator_uid="$(id -u)"

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

[[ -d "$secrets_root" && ! -L "$secrets_root" ]] ||
    fail \
        "expected a non-symlink secrets directory: $secrets_root" \
        "Rerun: make provider/deployment/init DEPLOYMENT=$deployment" \
        'If initialization reports a conflicting path, reconcile that path first.'
[[ "$(realpath -e -- "$secrets_root")" == "$repo_root/secrets/deployments/$deployment" ]] ||
    fail "secrets directory escapes the repository: $secrets_root"
[[ -d "$interpreter_secrets" && ! -L "$interpreter_secrets" ]] ||
    fail \
        "expected the interpreter secret directory: $interpreter_secrets" \
        "Rerun: make provider/deployment/init DEPLOYMENT=$deployment" \
        'If initialization reports a conflicting path, reconcile that path first.'
if [[ "$operator_uid" == 0 ]] && ! provider_secret_checkout_is_root_protected "$repo_root"; then
    fail 'root preparation requires a root-owned checkout path with no non-owner write access'
fi
command -v getfacl >/dev/null || fail 'getfacl is required; install the acl package'
command -v setfacl >/dev/null || fail 'setfacl is required; install the acl package'
secret_lock_fd=''
provider_secret_lock_directory "$secrets_root" secret_lock_fd ||
    fail "provider secret operation is busy: $deployment"
readonly secret_lock_fd

inventory_file="$(mktemp)"
trap 'rm -f -- "$inventory_file"' EXIT
find -P "$interpreter_secrets" -mindepth 1 -maxdepth 1 -print0 > "$inventory_file" ||
    fail "cannot inspect interpreter secret directory: $interpreter_secrets"
declare -a interpreter_secret_files=()
while IFS= read -r -d '' path; do
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "interpreter secret directory contains a symlink or non-file: $path"
    case "$path" in
        *.toml) interpreter_secret_files+=("$path") ;;
        *.example) ;;
        *) fail "unexpected interpreter secret filename: $path" ;;
    esac
done < "$inventory_file"
rm -f -- "$inventory_file"
trap - EXIT
(( ${#interpreter_secret_files[@]} > 0 )) ||
    fail 'interpreter secret directory contains no live TOML endpoint files'

secret_files=("${interpreter_secret_files[@]}")
if [[ -e "$signing_secret" || -L "$signing_secret" ]]; then
    [[ -f "$signing_secret" && ! -L "$signing_secret" ]] ||
        fail "provider signing secret is not a regular non-symlink file: $signing_secret"
    secret_files+=("$signing_secret")
fi

if [[ "$operator_uid" != 0 ]]; then
    for path in "$secrets_root" "$interpreter_secrets" "${secret_files[@]}"; do
        [[ "$(stat -Lc '%u' -- "$path")" == "$operator_uid" ]] ||
            fail "non-root operator does not own provider secret path: $path"
    done
else
    for path in "$secrets_root" "$interpreter_secrets"; do
        provider_secret_root_protected_directory "$path" ||
            fail "root operator requires a protected root:root-owned directory: $path"
    done
    for path in "${secret_files[@]}"; do
        [[ "$(stat -c '%u:%g' -- "$path")" == 0:0 ]] ||
            fail "root operator requires a root:root-owned provider secret path: $path"
    done
fi

changes_needed=0
provider_secret_has_acl "$secrets_root" "$provider_secret_root_acl" || changes_needed=1
provider_secret_has_acl "$interpreter_secrets" "$provider_secret_directory_acl" || changes_needed=1
for path in "${secret_files[@]}"; do
    provider_secret_has_acl "$path" "$provider_secret_file_acl" || changes_needed=1
done

if (( ! changes_needed )); then
    printf '%s\n' 'Provider secrets already grant exactly the required access.'
    exit 0
fi

printf '%s\n' \
    'This operation grants the fixed non-root provider access to its local secrets.' \
    '' \
    "  Deployment: $deployment" \
    "  Secret root: $secrets_root (kept owner-only)" \
    "  Interpreter directory: $interpreter_secrets" \
    "  Signing file: $signing_secret (prepared when present)" \
    "  Interpreter endpoint files found: ${#interpreter_secret_files[@]}" \
    "  Provider UID: $provider_secret_uid (receives read/traverse access only)" \
    '  Unix group and other users: no access' \
    ''
if [[ "$operator_uid" != 0 ]]; then
    printf '%s\n' \
        "Owner UID $operator_uid keeps ownership and read/write access." \
        ''
fi
printf '%s\n' \
    'Existing extended ACLs on these paths will be replaced by this exact policy.' \
    "The provider stays UID $provider_secret_uid; Compose needs no extra group or root privilege." \
    'Run this target again whenever a live secret file is added or replaced.' \
    'Secret contents are neither read nor printed by this operation.' \
    ''
printf 'Type prepare to replace the access-control lists: '
IFS= read -r confirmation || confirmation=''
[[ "$confirmation" == prepare ]] || fail 'provider secret preparation cancelled'

# Remove inherited or stale grants before installing the one deliberate
# cross-UID permission. Mode bits alone cannot express this exact boundary.
setfacl --physical --remove-default -- "$secrets_root"
setfacl --physical --remove-all -- "$secrets_root"
setfacl --physical --modify "$provider_secret_root_acl" -- "$secrets_root"
setfacl --physical --remove-default -- "$interpreter_secrets"
setfacl --physical --remove-all -- "$interpreter_secrets"
setfacl --physical --modify "$provider_secret_directory_acl" -- "$interpreter_secrets"
for path in "${secret_files[@]}"; do
    provider_secret_apply_file_acl "$path" ||
        fail "file ACL did not converge: $path"
done

# Directory ACLs are mutated directly above, so verify their final state here.
# File mutation already returns success only after the shared helper verifies it.
provider_secret_has_acl "$secrets_root" "$provider_secret_root_acl" ||
    fail "secret-root ACL did not converge: $secrets_root"
provider_secret_has_acl "$interpreter_secrets" "$provider_secret_directory_acl" ||
    fail "directory ACL did not converge: $interpreter_secrets"

printf 'Provider secret access prepared for UID %s.\n' "$provider_secret_uid"
