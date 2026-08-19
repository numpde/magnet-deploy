#!/usr/bin/env bash
# Publish and verify the exact E02 model release consumed by its runner. Source
# checkpoint and config names are operator inputs; the committed release uses
# stable runtime paths so replacing a scientifically selected model does not
# require changes to worker, image, or deployment code.
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"
readonly RUNNER_ROOT="$MODEL_ROOT/runner"
readonly RELEASE="$RUNNER_ROOT/release"
readonly OLD="$RELEASE.old"
readonly RESOURCE_PATHS="$RUNNER_ROOT/release-resource.paths"
readonly CHECKPOINT_PATH=runner/release/checkpoint.pt
readonly CONFIG_PATH=runner/release/config.yaml
readonly MANIFEST_PATH=runner/release/artifacts.sha256

[[ $# -eq 1 && ( "$1" == --check || "$1" == --write ) ]] ||
    fail "usage: $0 --check|--write"
readonly ACTION=$1

# Source projection and release publication consume the same model tree. Use
# the shared renderer directory as their common lock object so a release cannot
# hash resources while a closure replacement is changing them.
exec 9<"$REPO_ROOT/scripts"
if [[ "$ACTION" == --write ]]; then
    flock -x 9
else
    flock -s 9
fi

require_regular_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail "expected a regular non-symlink file: $1"
}

read_resource_paths() {
    require_regular_file "$RESOURCE_PATHS"
    mapfile -t resources < "$RESOURCE_PATHS"
    ((${#resources[@]} > 0)) || fail "empty E02 release resource inventory: $RESOURCE_PATHS"
    local previous='' path
    for path in "${resources[@]}"; do
        [[ -n "$path" && "$path" != /* && "$path" != *$'\r'* && \
            "$path" != *$'\n'* && "$path" != *$'\t'* ]] ||
            fail "invalid E02 release resource path: $path"
        [[ "$path" != . && "$path" != .. && "$path" != ./* && \
            "$path" != ../* && "$path" != */./* && "$path" != */../* && \
            "$path" != *//* ]] || fail "invalid E02 release resource path: $path"
        [[ -z "$previous" || "$previous" < "$path" ]] ||
            fail 'E02 release resource paths must be bytewise sorted and unique'
        require_regular_file "$MODEL_ROOT/$path"
        previous=$path
    done
}

read_resource_paths
readonly -a resources

check_manifest_inventory() (
    local manifest=$1 tmp
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    printf '%s\n' "${resources[@]}" "$CHECKPOINT_PATH" "$CONFIG_PATH" |
        LC_ALL=C sort > "$tmp/expected-paths"
    sed -nE 's/^[0-9a-f]{64}  (.+)$/\1/p' "$manifest" > "$tmp/manifest-paths"
    [[ "$(wc -l < "$tmp/manifest-paths")" == "$(wc -l < "$manifest")" ]] ||
        fail 'E02 release artifact manifest has an invalid record'
    cmp "$tmp/expected-paths" "$tmp/manifest-paths" ||
        fail 'E02 release artifact manifest has the wrong path inventory'
)

check_release_content() (
    local tmp
    [[ -d "$RELEASE" && ! -L "$RELEASE" ]] ||
        fail "expected a non-symlink E02 release directory: $RELEASE"
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    printf '%s\n' artifacts.sha256 checkpoint.pt config.yaml > "$tmp/expected"
    find "$RELEASE" -mindepth 1 -maxdepth 1 -printf '%f\n' |
        LC_ALL=C sort > "$tmp/observed"
    cmp "$tmp/expected" "$tmp/observed" ||
        fail 'E02 release directory has an unexpected path inventory'
    require_regular_file "$RELEASE/checkpoint.pt"
    require_regular_file "$RELEASE/config.yaml"
    require_regular_file "$RELEASE/artifacts.sha256"
    check_manifest_inventory "$RELEASE/artifacts.sha256"
    (cd "$MODEL_ROOT" && sha256sum --check --strict --quiet "$MANIFEST_PATH") ||
        fail 'E02 release artifact bytes differ from their reviewed identities'
)

if [[ "$ACTION" == --check ]]; then
    [[ ! -e "$OLD" && ! -L "$OLD" ]] ||
        fail "stale E02 release requires operator review: $OLD"
    check_release_content
    printf 'E02 release artifacts match their reviewed identities\n'
    exit 0
fi

[[ "${E02_CHECKPOINT_INPUT_ORIGIN:-}" == 'command line' ]] ||
    fail 'E02_CHECKPOINT must be set on the make command line'
[[ "${E02_CONFIG_INPUT_ORIGIN:-}" == 'command line' ]] ||
    fail 'E02_CONFIG must be set on the make command line'
readonly SOURCE_CHECKPOINT=${E02_CHECKPOINT_INPUT:-}
readonly SOURCE_CONFIG=${E02_CONFIG_INPUT:-}
[[ "$SOURCE_CHECKPOINT" == /* ]] || fail 'E02_CHECKPOINT must be an absolute path'
[[ "$SOURCE_CONFIG" == /* ]] || fail 'E02_CONFIG must be an absolute path'
require_regular_file "$SOURCE_CHECKPOINT"
require_regular_file "$SOURCE_CONFIG"

work=$(mktemp -d "$RUNNER_ROOT/.release.render.XXXXXX")
candidate="$work/release"
old_saved=0
installed=0

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 && installed == 1 )); then
        rm -rf --one-file-system "$RELEASE"
    fi
    if (( status != 0 && old_saved == 1 )); then
        mv --no-copy "$OLD" "$RELEASE"
        printf 'restored previous E02 release: %s\n' "$RELEASE" >&2
    fi
    rm -rf "$work"
    exit "$status"
}
trap cleanup EXIT

mkdir -m 0755 "$candidate"
cp -- "$SOURCE_CHECKPOINT" "$candidate/checkpoint.pt"
cp -- "$SOURCE_CONFIG" "$candidate/config.yaml"
chmod 0644 "$candidate/checkpoint.pt" "$candidate/config.yaml"
cmp -s -- "$SOURCE_CHECKPOINT" "$candidate/checkpoint.pt" ||
    fail 'E02 checkpoint changed while its release snapshot was copied'
cmp -s -- "$SOURCE_CONFIG" "$candidate/config.yaml" ||
    fail 'E02 config changed while its release snapshot was copied'

printf '%s\n' "${resources[@]}" "$CHECKPOINT_PATH" "$CONFIG_PATH" |
    LC_ALL=C sort > "$work/release-paths"
while IFS= read -r path; do
    case "$path" in
        "$CHECKPOINT_PATH") source=$candidate/checkpoint.pt ;;
        "$CONFIG_PATH") source=$candidate/config.yaml ;;
        *) source=$MODEL_ROOT/$path ;;
    esac
    digest=$(sha256sum "$source")
    printf '%s  %s\n' "${digest%% *}" "$path"
done < "$work/release-paths" > "$candidate/artifacts.sha256"
chmod 0644 "$candidate/artifacts.sha256"
check_manifest_inventory "$candidate/artifacts.sha256"

[[ ! -e "$RELEASE" && ! -L "$RELEASE" || -d "$RELEASE" && ! -L "$RELEASE" ]] ||
    fail "invalid E02 release directory: $RELEASE"
if [[ -d "$RELEASE" && -d "$OLD" ]]; then
    # A complete release plus OLD means installation committed before cleanup.
    # Its own exact manifest proves OLD is no longer rollback authority.
    check_release_content
    rm -rf --one-file-system "$OLD"
elif [[ ! -e "$RELEASE" && -d "$OLD" ]]; then
    mv --no-copy "$OLD" "$RELEASE"
    printf 'restored interrupted E02 release: %s\n' "$RELEASE" >&2
elif [[ -e "$OLD" || -L "$OLD" ]]; then
    fail "invalid E02 release rollback path: $OLD"
fi
# No running component reads this mutable checkout: runner image construction
# requires a clean committed revision and captures that Git object. These two
# renames therefore own interruption recovery for an authored release update,
# not live-reader availability.
if [[ -d "$RELEASE" ]]; then
    mv --no-copy "$RELEASE" "$OLD"
    old_saved=1
fi
mv --no-copy "$candidate" "$RELEASE"
installed=1
check_release_content
# Verification commits the new release. Cleanup may leave OLD for operator
# review, but it must never roll back to predecessor data that cleanup touched.
old_saved=0
installed=0
trap - EXIT
rm -rf "$work"
rm -rf --one-file-system "$OLD" ||
    fail "could not remove previous E02 release: $OLD"
printf 'wrote E02 release from %s\n' "$SOURCE_CHECKPOINT"
