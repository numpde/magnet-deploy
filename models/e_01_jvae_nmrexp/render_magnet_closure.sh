#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
shopt -s dotglob nullglob

readonly REVISION="dd16d0288619c765e806ef14a52663cd236bc7cb"
readonly EXPECTED_CLOSURE_SHA256="5e14385015f876df81bdceecbd177db2a8bf0612d0172d4b66801c589a14d63a"
readonly EXPECTED_SOURCE_MANIFEST_SHA256="770e8253537dbd225c74a3520b94b62608d3af141ed17ad20df648bf60a273e1"
readonly EXPECTED_ARTIFACTS_SHA256="c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996"
readonly SOURCE_PREFIX="src/magnet"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly PATHS_FILE="$SCRIPT_DIR/magnet_closure.paths"
readonly DESTINATION="$SCRIPT_DIR/magnet"
readonly OLD="$DESTINATION.old"
readonly SOURCE_MANIFEST="$SCRIPT_DIR/runner/magnet-closure.sha256"
readonly ARTIFACTS="$SCRIPT_DIR/runner/checkpoint-artifacts.sha256"
readonly TARGETS_ROOT="$SCRIPT_DIR/runner/targets"
readonly REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
readonly MODEL_CONTEXT_PREFIX="models/e_01_jvae_nmrexp/"
readonly -a RUNTIME_INPUTS=(
    magnet_provider/__init__.py
    magnet_provider/canonical_json.py
    magnet_provider/owner_session_endpoint.py
    magnet_provider/runner_session.py
    magnet_provider/e01/__init__.py
    magnet_provider/e01/runner_session.py
    models/e_01_jvae_nmrexp/runner/owner_session_supervisor.py
    models/e_01_jvae_nmrexp/runner/serve.sh
    models/e_01_jvae_nmrexp/runner/serving_worker.py
)

die() {
    printf '%s\n' "$*" >&2
    exit 2
}

check_artifact_manifest_identity() {
    local digest

    [[ -f "$ARTIFACTS" && ! -L "$ARTIFACTS" ]] ||
        die "not a regular checkpoint artifact manifest: $ARTIFACTS"
    digest=$(sha256sum "$ARTIFACTS")
    [[ ${digest%% *} == "$EXPECTED_ARTIFACTS_SHA256" ]] ||
        die "checkpoint artifact manifest differs from its reviewed identity"
}

[[ $# -eq 1 ]] || die "usage: $0 --check|--write|--check-contexts|--check-installed"
readonly ACTION=$1
[[ "$ACTION" == --check || "$ACTION" == --write || \
    "$ACTION" == --check-contexts || "$ACTION" == --check-installed ]] ||
    die "unsupported action: $ACTION"

# Target directories are the runner's declaration boundary. Derive every
# context projection from that inventory so a new target cannot silently miss
# source admission or drift checking through a second hand-maintained list.
[[ -d "$TARGETS_ROOT" && ! -L "$TARGETS_ROOT" ]] ||
    die "not a regular runner targets directory: $TARGETS_ROOT"
declare -a TARGETS=()
for target_root in "$TARGETS_ROOT"/*; do
    [[ -d "$target_root" && ! -L "$target_root" ]] ||
        die "not a regular runner target directory: $target_root"
    target=${target_root##*/}
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        die "invalid runner target name: $target"
    TARGETS+=("$target")
done
((${#TARGETS[@]} > 0)) || die "runner has no targets: $TARGETS_ROOT"
readonly -a TARGETS

# Lock the stable owning directory so manifest replacement cannot split peers
# across different lock objects. Checks may coexist; writes exclude all peers.
exec 9<"$SCRIPT_DIR"
if [[ "$ACTION" == --write ]]; then
    flock -x 9
else
    flock -s 9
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

# Git transports regular-file executable intent, not the checkout's umask bits.
normalized_git_file_mode() {
    local mode
    mode=$(stat -c %a -- "$1")
    if (( (8#$mode & 0100) != 0 )); then
        printf '100755\n'
    else
        printf '100644\n'
    fi
}

tree_manifest() {
    local root=$1 output=$2 entry rel mode sha

    [[ -d "$root" && ! -L "$root" ]] || die "not a regular directory: $root"
    : > "$output.unsorted"
    printf '.\td\n' >> "$output.unsorted"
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
            printf '%s\td\n' "$rel" >> "$output.unsorted"
        elif [[ -f "$entry" ]]; then
            mode=$(normalized_git_file_mode "$entry")
            sha=$(sha256sum "$entry")
            printf '%s\tf\t%s\t%s\n' "$rel" "$mode" "${sha%% *}" >> "$output.unsorted"
        else
            die "special file is not allowed in closure: $rel"
        fi
    done < "$output.entries"
    LC_ALL=C sort "$output.unsorted" > "$output"
    rm "$output.unsorted" "$output.entries"
}

append_context_path() {
    local output=$1 path=$2 parent

    printf '!%s\n' "$path" >> "$output"
    parent=${path%/*}
    while [[ "$parent" != "$path" ]]; do
        printf '!%s/\n' "$parent" >> "$output"
        path=$parent
        parent=${path%/*}
    done
}

append_context_input() {
    local output=$1 path=$2 source="$REPO_ROOT/$2"

    # Static negated leaves are executable build authority. Validate at the
    # SSoT that admits them; generated closure leaves are proven by their own
    # candidate/check lanes and intentionally use append_context_path instead.
    [[ -f "$source" && ! -L "$source" ]] ||
        die "not a regular runner context input: $source"
    append_context_path "$output" "$path"
}

render_runner_context_ignore() {
    local output=$1 target=$2 path
    shift 2
    local unsorted="$output.unsorted"

    : > "$unsorted"
    printf '%s\n' '*' > "$output"
    for path in "${paths[@]}"; do
        append_context_path "$unsorted" "${MODEL_CONTEXT_PREFIX}magnet/$path"
    done
    append_context_path \
        "$unsorted" "${MODEL_CONTEXT_PREFIX}runner/magnet-closure.sha256"
    for path in \
        "${MODEL_CONTEXT_PREFIX}runner/build-requirements.lock" \
        "${MODEL_CONTEXT_PREFIX}runner/checkpoint-artifacts.sha256" \
        "${MODEL_CONTEXT_PREFIX}runner/runner-entrypoint.sh" \
        "${MODEL_CONTEXT_PREFIX}runner/targets/$target/requirements.lock" \
        "$@"; do
        append_context_input "$unsorted" "$path"
    done
    LC_ALL=C sort -u "$unsorted" >> "$output"
    rm "$unsorted"
}

check_context_policy() {
    local rendered=$1 installed=$2

    [[ -f "$installed" && ! -L "$installed" ]] ||
        die "not a regular runner context policy: $installed"
    [[ "$(normalized_git_file_mode "$installed")" == 100644 ]] ||
        die "runner context policy must be non-executable: $installed"
    diff -u "$rendered" "$installed"
}

render_context_policies() {
    local parent=$1 target

    for target in "${TARGETS[@]}"; do
        render_runner_context_ignore \
            "$parent/$target.Dockerfile.runner.dockerignore" \
            "$target" \
            "${RUNTIME_INPUTS[@]}"
    done
}

check_context_policies() {
    local parent=$1 target

    for target in "${TARGETS[@]}"; do
        check_context_policy \
            "$parent/$target.Dockerfile.runner.dockerignore" \
            "$TARGETS_ROOT/$target/Dockerfile.runner.dockerignore"
    done
}

if [[ "$ACTION" == --check-contexts || "$ACTION" == --check-installed ]]; then
    if [[ "$ACTION" == --check-installed ]]; then
        [[ -f "$SOURCE_MANIFEST" && ! -L "$SOURCE_MANIFEST" ]] ||
            die "not a regular source manifest: $SOURCE_MANIFEST"
        source_manifest_digest=$(sha256sum "$SOURCE_MANIFEST")
        [[ ${source_manifest_digest%% *} == "$EXPECTED_SOURCE_MANIFEST_SHA256" ]] ||
            die "source manifest differs from its reviewed identity"
        check_artifact_manifest_identity
    fi
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    render_context_policies "$work"
    check_context_policies "$work"
    exit 0
fi

# Context projection is deliberately checkout-independent. Only closure reads
# need a sibling Git checkout and the reviewed artifact-manifest identity.
if [[ -z ${MAGNET_DIR:-} ]]; then
    [[ -n ${HOME:-} ]] || die "HOME or MAGNET_DIR is required for closure actions"
    MAGNET_DIR="$HOME/repos/magnet"
fi
readonly MAGNET_DIR
[[ "$MAGNET_DIR" == /* ]] || die "MAGNET_DIR must be an absolute checkout path"
git -C "$MAGNET_DIR" rev-parse --git-dir >/dev/null 2>&1 ||
    die "not a Git checkout: $MAGNET_DIR"
check_artifact_manifest_identity
git_object cat-file -e "$REVISION^{commit}"

render_source_manifest() {
    local closure=$1 output=$2 mode sha path

    : > "$output"
    while read -r mode sha path; do
        printf '%s  magnet/%s\n' "$sha" "$path" >> "$output"
    done < "$closure"
}

render() {
    local parent=$1 candidate=$2
    local closure="$parent/closure.manifest"
    local objects="$parent/objects.manifest" digest path mode oid

    resolve_closure "$closure" "$objects"
    render_source_manifest "$closure" "$parent/magnet-closure.sha256"
    source_manifest_digest=$(sha256sum "$parent/magnet-closure.sha256")
    [[ ${source_manifest_digest%% *} == "$EXPECTED_SOURCE_MANIFEST_SHA256" ]] || die \
        "source manifest differs from its reviewed identity"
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
    [[ -f "$SOURCE_MANIFEST" && ! -L "$SOURCE_MANIFEST" ]] ||
        die "not a regular source manifest: $SOURCE_MANIFEST"
    [[ "$(normalized_git_file_mode "$SOURCE_MANIFEST")" == 100644 ]] ||
        die "source manifest must be non-executable: $SOURCE_MANIFEST"
    diff -u "$work/magnet-closure.sha256" "$SOURCE_MANIFEST"
    render_context_policies "$work"
    check_context_policies "$work"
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
render_context_policies "$work"
context_candidates=()
for target in "${TARGETS[@]}"; do
    context_candidates+=("$work/$target.Dockerfile.runner.dockerignore")
done
chmod 0644 "$work/magnet-closure.sha256" "${context_candidates[@]}"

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
# Publish context projections only after their source tree is complete. A hard
# kill between these renames is visible to --check, never silently permissive.
mv -f "$work/magnet-closure.sha256" "$SOURCE_MANIFEST"
for target in "${TARGETS[@]}"; do
    mv -f \
        "$work/$target.Dockerfile.runner.dockerignore" \
        "$TARGETS_ROOT/$target/Dockerfile.runner.dockerignore"
done
# Installation is the commit point. Cleanup may leave OLD behind and fail, but
# must never replace the complete new tree with an OLD tree deletion has begun.
old_saved=0
rm -rf --one-file-system "$OLD"
trap - EXIT
rm -rf "$work"
printf 'wrote e01 closure from %s\n' "$REVISION"
