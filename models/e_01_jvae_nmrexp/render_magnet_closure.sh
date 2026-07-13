#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly REVISION="6f2575e1557f77d07dcf2bca8644a14a1b7190d5"
readonly EXPECTED_CLOSURE_SHA256="54da9e43a772872027fb100852bb3bb79f7cfddaee552abcf187c6483e0fd77f"
readonly SOURCE_PREFIX="src/magnet"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly PATHS_FILE="$SCRIPT_DIR/magnet_closure.paths"
readonly DESTINATION="$SCRIPT_DIR/magnet"
readonly OLD="$DESTINATION.old"
readonly MAGNET_DIR="${MAGNET_DIR:-$HOME/repos/magnet}"

die() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -eq 1 ]] || die "usage: $0 --check|--write"
readonly ACTION=$1
[[ "$ACTION" == --check || "$ACTION" == --write ]] || die "action must be --check or --write"
[[ "$MAGNET_DIR" == /* ]] || die "MAGNET_DIR must be an absolute checkout path"
git -C "$MAGNET_DIR" rev-parse --git-dir >/dev/null 2>&1 || die "not a Git checkout: $MAGNET_DIR"

# Lock the reviewed manifest inode rather than following a predictable name in
# a shared temporary directory. Checks may coexist; writes exclude all peers.
exec 9<"$PATHS_FILE"
if [[ "$ACTION" == --check ]]; then
    flock -s 9
else
    flock -x 9
fi

git_object() {
    GIT_LITERAL_PATHSPECS=1 GIT_NO_REPLACE_OBJECTS=1 git -C "$MAGNET_DIR" "$@"
}

mapfile -t paths < "$PATHS_FILE"
[[ ${#paths[@]} -gt 0 ]] || die "empty closure path manifest: $PATHS_FILE"

# A reviewed leaf list makes additions and removals visible in the deploy diff;
# accepting directories here would silently widen the release on sibling edits.
previous=""
for path in "${paths[@]}"; do
    [[ -n "$path" && "$path" != /* && "$path" != *$'\r'* && \
        "$path" != *$'\n'* && "$path" != *$'\t'* ]] || \
        die "invalid closure path: $path"
    IFS=/ read -ra components <<< "$path"
    for component in "${components[@]}"; do
        [[ -n "$component" && "$component" != . && "$component" != .. ]] || \
            die "invalid closure path: $path"
    done
    [[ -z "$previous" || "$previous" < "$path" ]] || \
        die "closure paths must be bytewise sorted and unique"
    previous=$path
done

git_object cat-file -e "$REVISION^{commit}"

resolve_closure() {
    local output=$1 objects=$2 path git_path entry metadata returned mode kind oid sha

    : > "$output"
    : > "$objects"
    for path in "${paths[@]}"; do
        git_path="$SOURCE_PREFIX/$path"
        entry="$(git_object ls-tree --full-tree "$REVISION" -- "$git_path")"
        [[ "$entry" == *$'\t'* && "$entry" != *$'\n'* ]] || \
            die "closure path is not one Git entry: $path"
        metadata=${entry%%$'\t'*}
        returned=${entry#*$'\t'}
        read -r mode kind oid <<< "$metadata"
        [[ "$returned" == "$git_path" ]] || die "Git returned the wrong closure path: $path"
        [[ "$kind" == blob && ( "$mode" == 100644 || "$mode" == 100755 ) ]] || \
            die "closure path is not one regular Git blob: $path"
        sha="$(git_object cat-file blob "$oid" | sha256sum)"
        printf '%s %s %s\n' "$mode" "${sha%% *}" "$path" >> "$output"
        printf '%s\t%s\t%s\n' "$mode" "$oid" "$path" >> "$objects"
    done
}

tree_manifest() {
    local root=$1 output=$2 entry rel mode sha

    [[ -d "$root" && ! -L "$root" ]] || die "not a regular directory: $root"
    : > "$output.unsorted"
    printf '.\td\t%s\n' "$(stat -c %a "$root")" >> "$output.unsorted"
    # A process-substitution producer can fail without failing the loop. Record
    # the walk first so an unreadable or disappearing subtree fails closed.
    find "$root" -mindepth 1 -print0 > "$output.entries"
    while IFS= read -r -d '' entry; do
        rel=${entry#"$root"/}
        [[ "$rel" != *$'\r'* && "$rel" != *$'\n'* && "$rel" != *$'\t'* ]] || \
            die "unsupported tree path: $rel"
        if [[ -L "$entry" ]]; then
            die "symlink is not allowed in closure: $rel"
        elif [[ -d "$entry" ]]; then
            printf '%s\td\t%s\n' "$rel" "$(stat -c %a "$entry")" >> "$output.unsorted"
        elif [[ -f "$entry" ]]; then
            mode=$(stat -c %a "$entry")
            sha=$(sha256sum "$entry")
            printf '%s\tf\t%s\t%s\n' "$rel" "$mode" "${sha%% *}" >> "$output.unsorted"
        else
            die "special file is not allowed in closure: $rel"
        fi
    done < "$output.entries"
    LC_ALL=C sort "$output.unsorted" > "$output"
    rm "$output.unsorted" "$output.entries"
}

render() {
    local parent=$1 candidate=$2
    local closure="$parent/closure.manifest"
    local objects="$parent/objects.manifest" digest path mode oid

    resolve_closure "$closure" "$objects"
    digest=$(sha256sum "$closure")
    [[ ${digest%% *} == "$EXPECTED_CLOSURE_SHA256" ]] || die \
        "pinned closure digest ${digest%% *} does not match reviewed $EXPECTED_CLOSURE_SHA256"

    mkdir -m 0755 "$candidate"
    while IFS=$'\t' read -r mode oid path; do
        mkdir -p "$candidate/$(dirname -- "$path")"
        git_object cat-file blob "$oid" > "$candidate/$path"
        chmod "${mode#100}" "$candidate/$path"
    done < "$objects"
    find "$candidate" -type d -exec chmod 0755 {} +
}

compare_trees() {
    local expected_root=$1 actual_root=$2 work=$3
    local expected="$work/expected.tree" actual="$work/installed.tree"

    tree_manifest "$expected_root" "$expected"
    tree_manifest "$actual_root" "$actual"
    diff -u "$expected" "$actual"
}

if [[ "$ACTION" == --check ]]; then
    [[ ! -e "$OLD" && ! -L "$OLD" ]] || die "stale cutover tree requires operator review: $OLD"
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    render "$work" "$work/magnet"
    compare_trees "$work/magnet" "$DESTINATION" "$work"
    printf 'e01 closure matches %s\n' "$REVISION"
    exit 0
fi

work=$(mktemp -d "$SCRIPT_DIR/.magnet.render.XXXXXX")
candidate="$work/magnet"
old_saved=0

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
        if (( old_saved == 1 )) && [[ ! -e "$DESTINATION" ]]; then
            mv --no-copy "$OLD" "$DESTINATION"
            printf 'restored previous closure: %s\n' "$DESTINATION" >&2
        fi
    fi
    rm -rf "$work"
    exit "$status"
}
trap cleanup EXIT

render "$work" "$candidate"

[[ ! -e "$DESTINATION" && ! -L "$DESTINATION" || \
    -d "$DESTINATION" && ! -L "$DESTINATION" ]] || die "invalid destination tree: $DESTINATION"
[[ ! -e "$OLD" && ! -L "$OLD" || -d "$OLD" && ! -L "$OLD" ]] || \
    die "invalid cutover tree: $OLD"

if [[ -d "$DESTINATION" && -d "$OLD" ]]; then
    # A hard kill after candidate installation leaves both trees. Exact
    # equality proves the destination is the completed install; OLD can then
    # be retried as cleanup without ever becoming rollback authority again.
    compare_trees "$candidate" "$DESTINATION" "$work"
    rm -rf --one-file-system "$OLD"
elif [[ ! -e "$DESTINATION" && -d "$OLD" ]]; then
    mv --no-copy "$OLD" "$DESTINATION"
    printf 'restored interrupted cutover: %s\n' "$DESTINATION" >&2
fi

if [[ -d "$DESTINATION" ]]; then
    mv --no-copy "$DESTINATION" "$OLD"
    old_saved=1
fi
mv --no-copy "$candidate" "$DESTINATION"
# Installation is the commit point. Cleanup may leave OLD behind and fail, but
# must never replace the complete new tree with an OLD tree deletion has begun.
old_saved=0
rm -rf --one-file-system "$OLD"
trap - EXIT
rm -rf "$work"
printf 'wrote e01 closure from %s\n' "$REVISION"
