#!/usr/bin/env bash

# Shared host-filesystem mechanics for provider input copies, proof fixtures,
# and operations serialized through a deployment's private secret directory.
# Callers retain ownership of path selection and transactions.

readonly provider_secret_uid=65532
readonly provider_fixture_directory_acl="user::rwx,user:$provider_secret_uid:r-x,group::---,mask::r-x,other::---"
readonly provider_fixture_file_acl="user::rw-,user:$provider_secret_uid:r--,group::---,mask::r--,other::---"

provider_secret_lock_directory() {
    [[ $# -eq 2 ]] || return 2
    local directory=$1
    local -n returned_fd=$2
    exec {returned_fd}<"$directory" || return
    flock -x -w 60 "$returned_fd"
}

provider_input_observed_acl() {
    getfacl --physical --absolute-names --omit-header --numeric -- "$1"
}

provider_input_has_acl() {
    local expected="${2//,/$'\n'}"
    [[ "$(provider_input_observed_acl "$1")" == "$expected" ]]
}

provider_input_apply_directory_acl() {
    [[ $# -eq 2 && "$2" =~ ^(0|[1-9][0-9]*)$ ]] || return 2
    local path=$1 host_uid=$2 owner_uid acl
    owner_uid="$(stat -Lc '%u' -- "$path")" || return
    if [[ "$owner_uid" == "$host_uid" ]]; then
        acl="user::r-x,group::---,mask::---,other::---"
    else
        acl="user::r-x,user:$host_uid:r-x,group::---,mask::r-x,other::---"
    fi
    setfacl --physical --remove-all -- "$path" || return
    setfacl --physical --modify "$acl" -- "$path" || return
    provider_input_has_acl "$path" "$acl"
}

provider_input_set_directory_tree_mode() (
    [[ $# -eq 2 ]] || return 2
    local path=$1 mode=$2 entry purpose status=0
    [[ "$mode" == 0550 || "$mode" == u+rwx ]] || return 2
    if [[ "$mode" == 0550 ]]; then
        purpose=publish
    else
        purpose=remove
    fi
    if [[ ! -d "$path" || -L "$path" ]]; then
        printf 'Cannot %s provider input directories: the selected tree is not a real directory.\n' "$purpose" >&2
        return 1
    fi
    chmod "$mode" -- "$path" 2>/dev/null || status=$?
    if (( status != 0 )); then
        printf 'Cannot %s provider input directories: directory permissions could not be changed.\n' "$purpose" >&2
        return "$status"
    fi
    shopt -s dotglob nullglob
    for entry in "$path"/*; do
        if [[ -L "$entry" ]]; then
            printf 'Cannot %s provider input directories: the tree contains a symbolic link.\n' "$purpose" >&2
            return 1
        fi
        [[ -d "$entry" ]] || continue
        provider_input_set_directory_tree_mode "$entry" "$mode" || return
    done
)
