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
    getfacl --absolute-names --omit-header --numeric -- "$1"
}

has_acl() {
    local expected="${2//,/$'\n'}"
    [[ "$(observed_acl "$1")" == "$expected" ]]
}

[[ -d "$secrets_root" && ! -L "$secrets_root" ]] ||
    fail "expected a non-symlink secrets directory: $secrets_root"
[[ "$(realpath -e -- "$secrets_root")" == "$repo_root/secrets" ]] ||
    fail "secrets directory escapes the repository: $secrets_root"
[[ -d "$interpreter_secrets" && ! -L "$interpreter_secrets" ]] ||
    fail "expected the interpreter secret directory: $interpreter_secrets"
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
fi

changes_needed=0
has_acl "$secrets_root" "$root_acl" || changes_needed=1
has_acl "$interpreter_secrets" "$directory_acl" || changes_needed=1
for path in "${secret_files[@]}"; do
    has_acl "$path" "$file_acl" || changes_needed=1
    if [[ "$operator_uid" == 0 ]]; then
        [[ "$(stat -Lc '%u:%g' -- "$path")" == 0:0 ]] || changes_needed=1
    fi
done
if [[ "$operator_uid" == 0 ]]; then
    for path in "$secrets_root" "$interpreter_secrets"; do
        [[ "$(stat -Lc '%u:%g' -- "$path")" == 0:0 ]] || changes_needed=1
    done
fi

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
if [[ "$operator_uid" == 0 ]]; then
    printf '%s\n' 'Root will also make these provider paths root:root owned.' ''
else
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

if [[ "$operator_uid" == 0 ]]; then
    chown 0:0 -- "$secrets_root" "$interpreter_secrets" "${secret_files[@]}"
fi

# Remove inherited or stale grants before installing the one deliberate
# cross-UID permission. Mode bits alone cannot express this exact boundary.
setfacl --remove-default -- "$secrets_root"
setfacl --remove-all -- "$secrets_root"
setfacl --modify "$root_acl" -- "$secrets_root"
setfacl --remove-default -- "$interpreter_secrets"
setfacl --remove-all -- "$interpreter_secrets"
setfacl --modify "$directory_acl" -- "$interpreter_secrets"
for path in "${secret_files[@]}"; do
    setfacl --remove-all -- "$path"
    setfacl --modify "$file_acl" -- "$path"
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
