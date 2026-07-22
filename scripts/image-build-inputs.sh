#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Derive an image's reusable identity and, for builds, materialize the exact
# committed files that identity covers. Keeping both operations here prevents
# a permissive Docker context from becoming a second, implicit input authority.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -ge 4 ]] || fail \
    "usage: $0 id|materialize provider <revision> <platform> [destination] | id|materialize runner <revision> <platform> <runner> <target> [destination]"
readonly action=$1
readonly role=$2
readonly revision=$3
readonly platform=$4
[[ "$action" == id || "$action" == materialize ]] ||
    fail 'image input action must be id or materialize'
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail 'image input revision must be one full lowercase Git commit id'
[[ "$platform" =~ ^[a-z0-9][a-z0-9_./-]*$ ]] ||
    fail 'image input platform contains unsupported characters'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
manifest=''
component=''
destination=''
case "$role" in
    provider)
        if [[ "$action" == id ]]; then
            [[ $# -eq 4 ]] || fail 'provider image input id accepts no additional arguments'
        else
            [[ $# -eq 5 ]] || fail 'provider image input materialization requires one destination'
            destination=$5
        fi
        manifest=containers/provider/image-inputs.txt
        component=provider
        ;;
    runner)
        if [[ "$action" == id ]]; then
            [[ $# -eq 6 ]] || fail 'runner image input id requires RUNNER and TARGET'
        else
            [[ $# -eq 7 ]] || fail 'runner image input materialization requires RUNNER, TARGET, and destination'
            destination=$7
        fi
        readonly runner=$5
        readonly target=$6
        [[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
            fail 'runner must start with a lowercase letter or digit and contain only lowercase letters, digits, and underscores'
        [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
            fail 'target must start with a lowercase letter or digit and contain only lowercase letters, digits, underscores, and hyphens'
        manifest="models/$runner/runner/image-inputs.txt"
        component="runner/$runner/$target"
        ;;
    *)
        fail 'image input role must be provider or runner'
        ;;
esac
readonly manifest component destination

GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
    git -C "$repo_root" cat-file -e "$revision^{commit}" 2>/dev/null ||
    fail "image input revision is not available in this checkout: $revision"

work=$(mktemp -d)
cleanup_work() {
    local primary_status=$? cleanup_status=0
    trap - EXIT
    if [[ -n "$work" && ( -e "$work" || -L "$work" ) ]]; then
        rm -rf -- "$work" || cleanup_status=$?
        if (( cleanup_status != 0 )); then
            if (( cleanup_status == 130 || cleanup_status == 143 )); then
                printf 'Image-input scratch cleanup was interrupted; the directory may remain: %s\n' \
                    "$work" >&2
                primary_status=$cleanup_status
            else
                printf 'Warning: could not remove image-input scratch directory; it may remain: %s\n' \
                    "$work" >&2
                (( primary_status != 0 )) || primary_status=$cleanup_status
            fi
        fi
    fi
    exit "$primary_status"
}
trap cleanup_work EXIT
manifest_entry="$(
    GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$repo_root" ls-tree --full-tree "$revision" -- "$manifest"
)"
[[ "$manifest_entry" == *$'\t'* && "$manifest_entry" != *$'\n'* ]] ||
    fail "image input manifest is not one committed Git file at $revision: $manifest"
manifest_metadata=${manifest_entry%%$'\t'*}
manifest_path=${manifest_entry#*$'\t'}
read -r manifest_mode manifest_kind manifest_oid manifest_extra <<< "$manifest_metadata"
[[ -z "${manifest_extra:-}" && "$manifest_path" == "$manifest" && \
    "$manifest_mode" == 100644 && "$manifest_kind" == blob && \
    "$manifest_oid" =~ ^[0-9a-f]{40}$ ]] ||
    fail "image input manifest must be one non-executable regular Git file: $manifest"
GIT_NO_REPLACE_OBJECTS=1 git -C "$repo_root" cat-file blob "$manifest_oid" \
    > "$work/manifest"

declare -a input_paths=()
declare -a declared_trees=()
previous=''
while IFS= read -r declared || [[ -n "$declared" ]]; do
    [[ -n "$declared" && "$declared" != *[$'\r\n\t']* ]] ||
        fail "image input manifest contains an empty or unsafe path: $manifest"
    [[ -z "$previous" || "$previous" < "$declared" ]] ||
        fail "image input manifest paths must be bytewise sorted and unique: $manifest"
    previous=$declared
    [[ "$declared" != /* ]] ||
        fail "image input manifest contains an absolute path: $manifest"
    declared_path=${declared%/}
    IFS=/ read -ra components <<< "$declared_path"
    for path_component in "${components[@]}"; do
        [[ -n "$path_component" && "$path_component" != . && "$path_component" != .. ]] ||
            fail "image input manifest contains an escaping path: $manifest"
    done
    for tree in "${declared_trees[@]}"; do
        [[ "$declared_path" != "$tree"/* ]] ||
            fail "image input manifest contains a path already selected by $tree/: $declared"
    done
    declared_entry="$(
        GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
            git -C "$repo_root" ls-tree --full-tree "$revision" -- \
                "$declared_path"
    )"
    [[ "$declared_entry" == *$'\t'* && "$declared_entry" != *$'\n'* ]] ||
        fail "image input path is not one committed Git entry: $declared"
    declared_metadata=${declared_entry%%$'\t'*}
    returned_path=${declared_entry#*$'\t'}
    read -r declared_mode declared_kind _ declared_extra <<< "$declared_metadata"
    [[ -z "${declared_extra:-}" && "$returned_path" == "$declared_path" ]] ||
        fail "Git returned the wrong image input path: $declared"
    if [[ "$declared" == */ ]]; then
        [[ "$declared_mode" == 040000 && "$declared_kind" == tree ]] ||
            fail "image input path ending in slash must be a Git tree: $declared"
        # Sorted manifests encounter a tree before any descendant. Remembering
        # that authority makes redundant declarations fail instead of changing
        # reviewed policy without changing the resulting identity.
        declared_trees+=("$declared_path")
    else
        [[ "$declared_kind" == blob && \
            ( "$declared_mode" == 100644 || "$declared_mode" == 100755 ) ]] ||
            fail "image input path without a slash must be a regular Git file: $declared"
    fi
    if [[ "$role" == runner ]]; then
        targets_path="models/$runner/runner/targets"
        case "$declared_path/" in
            "$targets_path/"*)
                fail "runner common image inputs must not select a target path: $declared"
                ;;
        esac
        case "$targets_path/" in
            "$declared_path/"*)
                fail "runner common image inputs must not contain the target tree: $declared"
                ;;
        esac
    fi
    input_paths+=("$declared")
done < "$work/manifest"
((${#input_paths[@]} > 0)) || fail "image input manifest is empty: $manifest"
if [[ "$role" == runner ]]; then
    # Target declarations have one image-specific leaf. Keeping it out of the
    # common manifest prevents one target lock from invalidating its siblings.
    target_lock="models/$runner/runner/targets/$target/requirements.lock"
    target_lock_entry="$(
        GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
            git -C "$repo_root" ls-tree --full-tree "$revision" -- \
                "$target_lock"
    )"
    [[ "$target_lock_entry" == *$'\t'* && "$target_lock_entry" != *$'\n'* ]] ||
        fail "runner target lock is not one committed Git file: $target_lock"
    target_lock_metadata=${target_lock_entry%%$'\t'*}
    target_lock_path=${target_lock_entry#*$'\t'}
    read -r target_lock_mode target_lock_kind target_lock_oid target_lock_extra \
        <<< "$target_lock_metadata"
    [[ -z "${target_lock_extra:-}" && "$target_lock_path" == "$target_lock" && \
        "$target_lock_mode" == 100644 && "$target_lock_kind" == blob && \
        "$target_lock_oid" =~ ^[0-9a-f]{40}$ ]] ||
        fail "runner target lock must be one non-executable regular Git file: $target_lock"
    input_paths+=("$target_lock")
fi

# The tree inventory fixes ordering and supplies immutable blobs for both
# hashing and capture. The versioned domain must change if these identity
# semantics ever change.
GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
    git -C "$repo_root" ls-tree -r -z --full-tree "$revision" -- \
    "${input_paths[@]}" > "$work/tree"

declare -a materialized_paths=()
declare -a materialized_modes=()
declare -a materialized_oids=()
previous=''
while IFS= read -r -d '' record; do
    [[ "$record" == *$'\t'* ]] || fail "Git returned malformed image input metadata for $component"
    metadata=${record%%$'\t'*}
    path=${record#*$'\t'}
    read -r mode kind oid extra <<< "$metadata"
    [[ -z "${extra:-}" && "$kind" == blob && \
        ( "$mode" == 100644 || "$mode" == 100755 ) && \
        "$oid" =~ ^[0-9a-f]{40}$ ]] ||
        fail "image input is not a regular Git file: $path"
    [[ -n "$path" && "$path" != /* && "$path" != *[$'\r\n\t']* && \
        ( -z "$previous" || "$previous" < "$path" ) ]] ||
        fail "Git returned unsafe, duplicate, or unordered image input paths for $component"
    previous=$path
    materialized_paths+=("$path")
    materialized_modes+=("$mode")
    materialized_oids+=("$oid")
done < "$work/tree"
((${#materialized_paths[@]} > 0)) ||
    fail "image input manifest selects no committed files: $manifest"

digest="$({
    printf 'magnet-deploy-image-input-v1\0component\0%s\0platform\0%s\0' \
        "$component" "$platform"
    for index in "${!materialized_paths[@]}"; do
        size="$(
            GIT_NO_REPLACE_OBJECTS=1 git -C "$repo_root" cat-file -s \
                "${materialized_oids[$index]}"
        )"
        [[ "$size" =~ ^(0|[1-9][0-9]*)$ ]] ||
            fail "Git returned an invalid image input size: ${materialized_paths[$index]}"
        printf 'path\0%s\0mode\0%s\0size\0%s\0' \
            "${materialized_paths[$index]}" \
            "${materialized_modes[$index]}" "$size"
        GIT_NO_REPLACE_OBJECTS=1 git -C "$repo_root" cat-file blob \
            "${materialized_oids[$index]}"
    done
} | sha256sum)"
readonly input_id="sha256:${digest%% *}"

if [[ "$action" == materialize ]]; then
    [[ -d "$destination" && ! -L "$destination" ]] ||
        fail "image build context destination must be a non-symlink directory: $destination"
    [[ -z "$(find "$destination" -mindepth 1 -print -quit)" ]] ||
        fail "image build context destination must be empty: $destination"
    umask 022
    for index in "${!materialized_paths[@]}"; do
        path=${materialized_paths[$index]}
        output="$destination/$path"
        mkdir -p -- "${output%/*}"
        GIT_NO_REPLACE_OBJECTS=1 git -C "$repo_root" cat-file blob \
            "${materialized_oids[$index]}" > "$output"
        chmod "${materialized_modes[$index]#100}" "$output"
    done
fi

completed_work=$work
work=''
trap - EXIT
cleanup_status=0
rm -rf -- "$completed_work" || cleanup_status=$?
(( cleanup_status == 0 )) || {
    printf 'Cannot publish the image input ID: its scratch directory could not be removed and may remain: %s\n' \
        "$completed_work" >&2
    exit "$cleanup_status"
}
printf '%s\n' "$input_id"
