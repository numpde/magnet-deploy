#!/usr/bin/env bash

# Shared host-filesystem policy for secrets read by the fixed provider UID.
# Callers retain ownership of path selection, confirmation, and transactions.

readonly provider_secret_uid=65532
readonly provider_secret_root_acl='user::rwx,group::---,other::---'
readonly provider_secret_directory_acl="user::rwx,user:$provider_secret_uid:r-x,group::---,mask::r-x,other::---"
readonly provider_secret_file_acl="user::rw-,user:$provider_secret_uid:r--,group::---,mask::r--,other::---"
readonly provider_frozen_directory_acl="user::r-x,user:$provider_secret_uid:r-x,group::---,mask::r-x,other::---"
readonly provider_frozen_file_acl="user::r--,user:$provider_secret_uid:r--,group::---,mask::r--,other::---"

provider_secret_lock_directory() {
    [[ $# -eq 2 ]] || return 2
    local directory=$1
    local -n returned_fd=$2
    exec {returned_fd}<"$directory" || return
    flock -x -w 60 "$returned_fd"
}

provider_secret_observed_acl() {
    getfacl --physical --absolute-names --omit-header --numeric -- "$1"
}

provider_secret_has_acl() {
    local expected="${2//,/$'\n'}"
    [[ "$(provider_secret_observed_acl "$1")" == "$expected" ]]
}

provider_secret_apply_file_acl() {
    local path=$1
    provider_secret_has_acl "$path" "$provider_secret_file_acl" && return
    setfacl --physical --remove-all -- "$path"
    setfacl --physical --modify "$provider_secret_file_acl" -- "$path"
    provider_secret_has_acl "$path" "$provider_secret_file_acl"
}

provider_secret_freeze_file_acl() {
    local path=$1
    setfacl --physical --remove-all -- "$path" || return
    setfacl --physical --modify "$provider_frozen_file_acl" -- "$path" || return
    provider_secret_has_acl "$path" "$provider_frozen_file_acl"
}

provider_secret_freeze_directory_acl() {
    local path=$1
    setfacl --physical --remove-all -- "$path" || return
    setfacl --physical --modify "$provider_frozen_directory_acl" -- "$path" || return
    provider_secret_has_acl "$path" "$provider_frozen_directory_acl"
}

provider_secret_root_protected_directory() {
    local facts permissions
    [[ -d "$1" && ! -L "$1" ]] || return 1
    facts="$(stat -c '%u:%g %A' -- "$1")" || return 1
    [[ "${facts%% *}" == 0:0 ]] || return 1
    permissions="${facts#* }"
    # POSIX ACL masks appear in the group mode bits. Reject write there even
    # when the owning group itself has no named write grant.
    [[ "${permissions:5:1}" != w && "${permissions:8:1}" != w ]]
}

provider_secret_checkout_is_root_protected() {
    local path=$1
    while true; do
        provider_secret_root_protected_directory "$path" || return 1
        [[ "$path" == / ]] && return 0
        path="$(dirname -- "$path")"
    done
}
