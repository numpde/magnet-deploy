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
    "usage: $0 id provider <revision> <platform> [product] | materialize provider <revision> <platform> [product] <destination> | id|materialize runner <revision> <platform> <runner> <target> [destination]"
readonly action=$1
readonly role=$2
readonly revision=$3
readonly platform=$4
[[ "$action" == id || "$action" == materialize || "$action" == materialize-stream ]] ||
    fail 'image input action must be id, materialize or materialize-stream'
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail 'image input revision must be one full lowercase Git commit id'
[[ "$platform" =~ ^[a-z0-9][a-z0-9_./-]*$ ]] ||
    fail 'image input platform contains unsupported characters'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
component=''
destination=''
allowlist=''
product_selection=default
declare -a manifests=()
declare -a direct_input_paths=()
case "$role" in
    provider)
        if [[ "$action" == id ]]; then
            [[ $# -eq 4 || $# -eq 5 ]] || fail 'Cannot identify provider image inputs: supply revision, platform and at most one product key.'
            [[ $# -eq 4 ]] || product_selection=$5
        elif [[ "$action" == materialize-stream ]]; then
            [[ $# -eq 7 ]] || fail 'streamed provider capture requires product, destination and source allowlist.'
            product_selection=$5
            destination=$6
            allowlist=$7
        else
            [[ $# -eq 5 || $# -eq 6 ]] || fail 'Cannot capture provider image inputs: supply revision, platform, an optional product key and one destination.'
            destination=${!#}
            [[ $# -eq 5 ]] || product_selection=$5
        fi
        [[ "$product_selection" =~ ^[a-z][a-z0-9]*(_[a-z0-9]+)*$ && ${#product_selection} -le 128 ]] || \
            fail 'Cannot select provider image inputs: the product key must use 1-128 lowercase ASCII letters, digits and single separating underscores, starting with a letter.'
        component=provider
        ;;
    runner)
        if [[ "$action" == id ]]; then
            [[ $# -eq 6 ]] || fail 'runner image input id requires RUNNER and TARGET'
        elif [[ "$action" == materialize-stream ]]; then
            [[ $# -eq 8 ]] || fail 'streamed runner capture requires RUNNER, TARGET, destination and source allowlist.'
            destination=$7
            allowlist=$8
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
        manifests=("models/$runner/runner/image-inputs.txt")
        component="runner/$runner/$target"
        ;;
    *)
        fail 'image input role must be provider or runner'
        ;;
esac
readonly component destination product_selection allowlist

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

committed_regular_blob_oid() {
    local path=$1 entry metadata returned mode kind oid extra
    entry="$(GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$repo_root" ls-tree --full-tree "$revision" -- "$path")"
    [[ "$entry" == *$'\t'* && "$entry" != *$'\n'* ]] ||
        fail "image input declaration is not one committed Git file at $revision: $path"
    metadata=${entry%%$'\t'*}
    returned=${entry#*$'\t'}
    read -r mode kind oid extra <<< "$metadata"
    [[ -z "${extra:-}" && "$returned" == "$path" && "$mode" == 100644 && \
        "$kind" == blob && "$oid" =~ ^[0-9a-f]{40}$ ]] ||
        fail "image input declaration must be one non-executable regular Git file: $path"
    printf '%s\n' "$oid"
}

capture_committed_regular_file() {
    local path=$1 output=$2 oid
    oid="$(committed_regular_blob_oid "$path")" || return
    GIT_NO_REPLACE_OBJECTS=1 git -C "$repo_root" cat-file blob "$oid" > "$output"
}

select_provider_input_manifests() {
    # Read product membership from the same immutable revision as its packages;
    # the public dispatcher owns which product keys operators may select.
    local product="products/$product_selection/provider-deployment.toml" member
    capture_committed_regular_file "$product" "$work/provider-product.toml" || return
    python3 -B -P "$repo_root/scripts/toml-to-bash.py" strings \
        "$work/provider-product.toml" implementation_manifests \
        > "$work/implementation-manifests" || return
    manifests=(containers/provider/image-inputs.txt "${product%/*}/provider/image-inputs.txt")
    direct_input_paths=("$product")
    while IFS= read -r member || [[ -n "$member" ]]; do
        manifests+=("${member%/deployment.toml}/image-inputs.txt")
        direct_input_paths+=("$member")
    done < "$work/implementation-manifests"
}

[[ "$role" != provider ]] || select_provider_input_manifests
mkdir "$work/manifests"
: > "$work/combined-manifest"
for index in "${!manifests[@]}"; do
    manifest=${manifests[$index]}
    captured="$work/manifests/$index"
    capture_committed_regular_file "$manifest" "$captured" || exit $?
    [[ -s "$captured" ]] || fail "image input manifest is empty: $manifest"
    sort -c -u "$captured" 2>/dev/null ||
        fail "image input manifest paths must be bytewise sorted and unique: $manifest"
    cat "$captured" >> "$work/combined-manifest"
done
((${#direct_input_paths[@]} == 0)) ||
    printf '%s\n' "${direct_input_paths[@]}" >> "$work/combined-manifest"
sort "$work/combined-manifest" > "$work/manifest"
readonly manifest_description="${manifests[*]}"

declare -a input_paths=()
declare -a declared_trees=()
previous=''
while IFS= read -r declared || [[ -n "$declared" ]]; do
    [[ -n "$declared" && "$declared" != *[$'\r\n\t']* ]] ||
        fail "image input manifest contains an empty or unsafe path: $manifest_description"
    [[ -z "$previous" || "$previous" < "$declared" ]] ||
        fail "image input manifests overlap: $manifest_description"
    previous=$declared
    [[ "$declared" != /* ]] ||
        fail "image input manifest contains an absolute path: $manifest_description"
    declared_path=${declared%/}
    IFS=/ read -ra components <<< "$declared_path"
    for path_component in "${components[@]}"; do
        [[ -n "$path_component" && "$path_component" != . && "$path_component" != .. ]] ||
            fail "image input manifest contains an escaping path: $manifest_description"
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
((${#input_paths[@]} > 0)) || fail "image input manifests are empty: $manifest_description"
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

if [[ "$action" == materialize || "$action" == materialize-stream ]]; then
    [[ -d "$destination" && ! -L "$destination" ]] ||
        fail "image build context destination must be a non-symlink directory: $destination"
    [[ -z "$(find "$destination" -mindepth 1 -print -quit)" ]] ||
        fail "image build context destination must be empty: $destination"
fi

: > "$work/source-records"
for index in "${!materialized_paths[@]}"; do
    printf '%s\t%s\t%s\n' "${materialized_paths[$index]}" \
        "${materialized_modes[$index]}" "${materialized_oids[$index]}" >> "$work/source-records"
done
umask 022
# One immutable blob read supplies identity, capture and stream hashes together.
input_id="$(GIT_NO_REPLACE_OBJECTS=1 python3 -I -B - "$repo_root" "$destination" \
    "$work/source-records" "$allowlist" "$role" "$component" "$platform" "$action" <<'PY'
import hashlib, json, os, pathlib, re, subprocess, sys
repo, destination, records, output, role, component, platform, action = sys.argv[1:]
def capture():
    digest = hashlib.sha256()
    digest.update(f'magnet-deploy-image-input-v1\0component\0{component}\0platform\0{platform}\0'.encode())
    entries = []
    with subprocess.Popen(['git', '-C', repo, 'cat-file', '--batch'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
        try:
            for record in pathlib.Path(records).read_text().split('\n')[:-1]:
                path, mode, oid = record.split('\t')
                git.stdin.write((oid + '\n').encode())
                git.stdin.flush()
                header = git.stdout.readline().split()
                if (len(header) != 3 or header[:2] != [oid.encode(), b'blob']
                        or not re.fullmatch(rb'0|[1-9][0-9]*', header[2])):
                    raise SystemExit('Cannot read committed image inputs: Git did not return the requested blob.')
                size = int(header[2])
                data = git.stdout.read(size)
                if len(data) != size or git.stdout.read(1) != b'\n':
                    raise SystemExit('Cannot read committed image inputs: Git returned incomplete blob data.')
                digest.update(f'path\0{path}\0mode\0{mode}\0size\0{size}\0'.encode())
                digest.update(data)
                if action != 'id':
                    target = pathlib.Path(destination) / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    target.chmod(int(mode, 8) & 0o777)
                    if action == 'materialize-stream':
                        entries.append({'path': str(target),
                                        'destination': ('source/' if role == 'provider' else '') + path,
                                        'sha256': hashlib.sha256(data).hexdigest(), 'executable': mode == '100755'})
        finally:
            git.stdin.close()
            git.stdout.close()
        if git.wait() != 0:
            raise SystemExit('Cannot read committed image inputs: the Git blob reader exited unsuccessfully.')
    if action == 'materialize-stream':
        with open(output, 'x') as stream:
            json.dump(entries, stream, sort_keys=True)
    print('sha256:' + digest.hexdigest())

try:
    capture()
except OSError as error:
    detail = os.strerror(error.errno) if error.errno else 'local input access failed'
    raise SystemExit(f'Cannot prepare committed image inputs: {detail}.') from None
PY
)"
readonly input_id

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
