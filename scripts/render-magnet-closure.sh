#!/usr/bin/env bash
# Render and verify a model's reviewed Magnet source closure from one pinned
# Git revision. Model-owned wrappers select the revision, leaf-path manifest,
# and expected identities; this shared implementation owns deterministic Git
# extraction, exact installed-tree comparison, and interruption-safe
# replacement. Its MAGNET_CLOSURE_* environment is an internal wrapper
# contract, not deployment configuration.
set -euo pipefail
export LC_ALL=C
shopt -s dotglob nullglob

readonly MODEL_LABEL="${MAGNET_CLOSURE_MODEL_LABEL:?set MAGNET_CLOSURE_MODEL_LABEL}"
readonly MODEL_ROOT="${MAGNET_CLOSURE_MODEL_ROOT:?set MAGNET_CLOSURE_MODEL_ROOT}"
readonly REVISION="${MAGNET_CLOSURE_REVISION:?set MAGNET_CLOSURE_REVISION}"
readonly FETCH_REF="${MAGNET_CLOSURE_FETCH_REF:?cannot run source closure action: the model wrapper must select its Git fetch ref}"
readonly EXPECTED_CLOSURE_SHA256="${MAGNET_CLOSURE_EXPECTED_SHA256:?set MAGNET_CLOSURE_EXPECTED_SHA256}"
readonly EXPECTED_SOURCE_MANIFEST_SHA256="${MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256:?set MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256}"
readonly SOURCE_PREFIX="src/magnet"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$SCRIPT_DIR/..")"
readonly PATHS_FILE="$MODEL_ROOT/magnet_closure.paths"
readonly DESTINATION="$MODEL_ROOT/magnet"
readonly OLD="$DESTINATION.old"
readonly SOURCE_MANIFEST="${MAGNET_CLOSURE_SOURCE_MANIFEST_PATH:?set MAGNET_CLOSURE_SOURCE_MANIFEST_PATH}"

die() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly OPERATOR_GIT="$REPO_ROOT/scripts/operator-git.sh"
[[ -f "$OPERATOR_GIT" && ! -L "$OPERATOR_GIT" ]] ||
    die "expected a regular non-symlink operator Git library: $OPERATOR_GIT"
# shellcheck source=scripts/operator-git.sh
source "$OPERATOR_GIT"

[[ $# -eq 1 ]] || die "usage: $0 --check|--write|--check-installed"
readonly ACTION=$1
[[ "$ACTION" == --check || "$ACTION" == --write || \
    "$ACTION" == --check-installed ]] ||
    die "unsupported action: $ACTION"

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

if [[ "$ACTION" == --check-installed ]]; then
    [[ -f "$SOURCE_MANIFEST" && ! -L "$SOURCE_MANIFEST" ]] ||
        die "not a regular source manifest: $SOURCE_MANIFEST"
    source_manifest_digest=$(sha256sum "$SOURCE_MANIFEST")
    [[ ${source_manifest_digest%% *} == "$EXPECTED_SOURCE_MANIFEST_SHA256" ]] ||
        die "source manifest differs from its reviewed identity"
    (cd "$MODEL_ROOT" && sha256sum --check --strict --quiet "$SOURCE_MANIFEST") ||
        die "installed source bytes differ from their reviewed identities"
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    printf 'magnet/%s\n' "${paths[@]}" > "$work/expected-paths"
    sed -E 's/^[0-9a-f]{64}  //' "$SOURCE_MANIFEST" > "$work/manifest-paths"
    cmp "$work/expected-paths" "$work/manifest-paths" ||
        die "source manifest has the wrong path inventory"
    exit 0
fi

if [[ -z ${MAGNET_DIR:-} ]]; then
    [[ -n ${HOME:-} ]] || die "HOME or MAGNET_DIR is required for closure actions"
    MAGNET_DIR="$HOME/repos/magnet"
fi
readonly MAGNET_DIR
[[ "$MAGNET_DIR" == /* ]] || die "MAGNET_DIR must be an absolute checkout path"
require_pinned_git_revision magnet "$MAGNET_DIR" "$REVISION" origin "$FETCH_REF" || exit $?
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
    printf '%s closure matches %s\n' "$MODEL_LABEL" "$REVISION"
    exit 0
fi

checkout_revision=$(git -C "$REPO_ROOT" rev-parse HEAD)
run=$(python3 -B "$REPO_ROOT/make/bootstrap/acquisition/tools/work.py" --root "$REPO_ROOT" begin --operation prepare \
    --profile "closure-$(basename "$MODEL_ROOT")" --engine host --revision "$checkout_revision" --output closure.json)
work="$run/inputs"
umask 077
candidate="$work/magnet"
closure_transaction=staging

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
        case "$closure_transaction" in
            predecessor_saved|closure_installation_started)
                if [[ -d "$OLD" && ! -e "$DESTINATION" && ! -L "$DESTINATION" ]]; then
                    mv --no-copy "$OLD" "$DESTINATION"
                    printf 'restored previous closure: %s\n' "$DESTINATION" >&2
                fi
                ;;
            staging|committed) ;;
        esac
    fi
    exit "$status"
}
trap cleanup EXIT
[[ $(stat -c %d "$work") == $(stat -c %d "$MODEL_ROOT") ]] || die 'Cannot publish the closure atomically: tmp and the model must share a filesystem.'

render "$work" "$candidate"
chmod 0644 "$work/magnet-closure.sha256"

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
    closure_transaction=predecessor_saved
fi
# Record the uncertain effect before the rename: mv may install the candidate
# and still report failure. Destination existence then decides whether cleanup
# restores the predecessor or leaves the installed candidate for an exact rerun.
closure_transaction=closure_installation_started
mv --no-copy "$candidate" "$DESTINATION"
# Installing the candidate revokes rollback authority before manifest
# publication: a failed manifest rename may still have taken effect. A rerun
# compares the exact installed tree before completing the same publication.
mv -f "$work/magnet-closure.sha256" "$SOURCE_MANIFEST"
# Manifest publication commits the coherent closure. Cleanup may leave OLD
# behind and fail, but must never replace the committed tree with a predecessor
# whose deletion has begun.
closure_transaction=committed
rm -rf --one-file-system "$OLD"
digest=$(sha256sum "$SOURCE_MANIFEST")
printf '{"source_revision":"%s","manifest_sha256":"%s"}\n' "$REVISION" "${digest%% *}" > "$run/closure.json"
python3 -B "$REPO_ROOT/make/bootstrap/acquisition/tools/work.py" --root "$REPO_ROOT" complete "$run"
trap - EXIT
printf 'wrote %s closure from %s\n' "$MODEL_LABEL" "$REVISION"
