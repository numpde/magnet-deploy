#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly provider_uid=65532
readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly secrets_root="$repo_root/secrets"
readonly signing_secret="$secrets_root/provider.signing.private.json"
readonly interpreter_secrets="$secrets_root/openai-chat-completions.d"
readonly operator_uid="$(id -u)"
readonly root_acl='user::rwx,group::---,other::---'
readonly directory_acl="user::rwx,user:$provider_uid:r-x,group::---,mask::r-x,other::---"
readonly file_acl="user::rw-,user:$provider_uid:r--,group::---,mask::r--,other::---"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

observed_acl() {
    getfacl --physical --absolute-names --omit-header --numeric -- "$1"
}

has_acl() {
    local expected="${2//,/$'\n'}"
    [[ "$(observed_acl "$1")" == "$expected" ]]
}

root_protected_directory() {
    local facts permissions
    [[ -d "$1" && ! -L "$1" ]] || return 1
    facts="$(stat -c '%u:%g %A' -- "$1")" || return 1
    [[ "${facts%% *}" == 0:0 ]] || return 1
    permissions="${facts#* }"
    # The POSIX ACL mask is reflected in group mode bits, so these two
    # positions cover effective named-user, group, and other write access.
    [[ "${permissions:5:1}" != w && "${permissions:8:1}" != w ]]
}

checkout_ancestors_are_root_protected() {
    local path="$repo_root"
    while true; do
        root_protected_directory "$path" || return 1
        [[ "$path" == / ]] && return 0
        path="$(dirname -- "$path")"
    done
}

[[ -d "$secrets_root" && ! -L "$secrets_root" ]] ||
    fail "expected a non-symlink secrets directory: $secrets_root"
[[ "$(realpath -e -- "$secrets_root")" == "$repo_root/secrets" ]] ||
    fail "secrets directory escapes the repository: $secrets_root"
[[ -d "$interpreter_secrets" && ! -L "$interpreter_secrets" ]] ||
    fail "expected the interpreter secret directory: $interpreter_secrets"
if [[ "$operator_uid" == 0 ]] && ! checkout_ancestors_are_root_protected; then
    fail 'root preparation requires a root-owned checkout path with no non-owner write access'
fi
command -v getfacl >/dev/null || fail 'getfacl is required; install the acl package'
command -v setfacl >/dev/null || fail 'setfacl is required; install the acl package'

declare -a interpreter_secret_files=()
while IFS= read -r -d '' path; do
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "interpreter secret directory contains a symlink or non-file: $path"
    case "$path" in
        *.toml) interpreter_secret_files+=("$path") ;;
        *.example) ;;
        *) fail "unexpected interpreter secret filename: $path" ;;
    esac
done < <(find -P "$interpreter_secrets" -mindepth 1 -maxdepth 1 -print0)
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
        root_protected_directory "$path" ||
            fail "root operator requires a protected root:root-owned directory: $path"
    done
    for path in "${secret_files[@]}"; do
        [[ "$(stat -c '%u:%g' -- "$path")" == 0:0 ]] ||
            fail "root operator requires a root:root-owned provider secret path: $path"
    done
fi

changes_needed=0
has_acl "$secrets_root" "$root_acl" || changes_needed=1
has_acl "$interpreter_secrets" "$directory_acl" || changes_needed=1
for path in "${secret_files[@]}"; do
    has_acl "$path" "$file_acl" || changes_needed=1
done

if (( ! changes_needed )); then
    printf '%s\n' 'Provider secrets already grant exactly the required access.'
    exit 0
fi

printf '%s\n' \
    'This operation grants the fixed non-root provider access to its local secrets.' \
    '' \
    "  Secret root: $secrets_root (kept owner-only)" \
    "  Interpreter directory: $interpreter_secrets" \
    "  Signing file: $signing_secret (prepared when present)" \
    "  Interpreter endpoint files found: ${#interpreter_secret_files[@]}" \
    "  Provider UID: $provider_uid (receives read/traverse access only)" \
    '  Unix group and other users: no access' \
    ''
if [[ "$operator_uid" != 0 ]]; then
    printf '%s\n' \
        "Owner UID $operator_uid keeps ownership and read/write access." \
        ''
fi
printf '%s\n' \
    'Existing extended ACLs on these paths will be replaced by this exact policy.' \
    'The provider stays UID 65532; Compose needs no extra group or root privilege.' \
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
setfacl --physical --modify "$root_acl" -- "$secrets_root"
setfacl --physical --remove-default -- "$interpreter_secrets"
setfacl --physical --remove-all -- "$interpreter_secrets"
setfacl --physical --modify "$directory_acl" -- "$interpreter_secrets"
for path in "${secret_files[@]}"; do
    setfacl --physical --remove-all -- "$path"
    setfacl --physical --modify "$file_acl" -- "$path"
done

# Verify final authority rather than treating successful mutation calls as
# proof that the filesystem retained POSIX ACLs.
has_acl "$secrets_root" "$root_acl" ||
    fail "secret-root ACL did not converge: $secrets_root"
has_acl "$interpreter_secrets" "$directory_acl" ||
    fail "directory ACL did not converge: $interpreter_secrets"
for path in "${secret_files[@]}"; do
    has_acl "$path" "$file_acl" ||
        fail "file ACL did not converge: $path"
done

printf '%s\n' 'Provider secret access prepared for UID 65532.'
