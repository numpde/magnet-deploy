#!/usr/bin/env bash
# Publish and verify one model-owned checkpoint release. Implementation
# wrappers own operator input names and scientific resource selection; this
# script owns the stable checkpoint/config slots and filesystem transaction.
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly MODEL_LABEL="${CHECKPOINT_RELEASE_MODEL_LABEL:?set CHECKPOINT_RELEASE_MODEL_LABEL}"
readonly MODEL_ROOT="${CHECKPOINT_RELEASE_MODEL_ROOT:?set CHECKPOINT_RELEASE_MODEL_ROOT}"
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
exec 9<"$SCRIPT_DIR"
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
    ((${#resources[@]} > 0)) || fail "empty $MODEL_LABEL release resource inventory: $RESOURCE_PATHS"
    local previous='' path
    for path in "${resources[@]}"; do
        [[ -n "$path" && "$path" != /* && "$path" != *$'\r'* && \
            "$path" != *$'\n'* && "$path" != *$'\t'* ]] ||
            fail "invalid $MODEL_LABEL release resource path: $path"
        [[ "$path" != . && "$path" != .. && "$path" != ./* && \
            "$path" != ../* && "$path" != */./* && "$path" != */../* && \
            "$path" != *//* ]] || fail "invalid $MODEL_LABEL release resource path: $path"
        [[ -z "$previous" || "$previous" < "$path" ]] ||
            fail "$MODEL_LABEL release resource paths must be bytewise sorted and unique"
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
        fail "$MODEL_LABEL release artifact manifest has an invalid record"
    cmp "$tmp/expected-paths" "$tmp/manifest-paths" ||
        fail "$MODEL_LABEL release artifact manifest has the wrong path inventory"
)

check_release_content() (
    local tmp
    [[ -d "$RELEASE" && ! -L "$RELEASE" ]] ||
        fail "expected a non-symlink $MODEL_LABEL release directory: $RELEASE"
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    printf '%s\n' artifacts.sha256 checkpoint.pt config.yaml > "$tmp/expected"
    find "$RELEASE" -mindepth 1 -maxdepth 1 -printf '%f\n' |
        LC_ALL=C sort > "$tmp/observed"
    cmp "$tmp/expected" "$tmp/observed" ||
        fail "$MODEL_LABEL release directory has an unexpected path inventory"
    require_regular_file "$RELEASE/checkpoint.pt"
    require_regular_file "$RELEASE/config.yaml"
    require_regular_file "$RELEASE/artifacts.sha256"
    check_manifest_inventory "$RELEASE/artifacts.sha256"
    (cd "$MODEL_ROOT" && sha256sum --check --strict --quiet "$MANIFEST_PATH") ||
        fail "$MODEL_LABEL release artifact bytes differ from their reviewed identities"
)

if [[ "$ACTION" == --check ]]; then
    [[ ! -e "$OLD" && ! -L "$OLD" ]] ||
        fail "stale $MODEL_LABEL release requires operator review: $OLD"
    check_release_content
    printf '%s release artifacts match their reviewed identities\n' "$MODEL_LABEL"
    exit 0
fi

readonly SOURCE_CHECKPOINT=${CHECKPOINT_RELEASE_SOURCE_CHECKPOINT:-}
readonly SOURCE_CONFIG=${CHECKPOINT_RELEASE_SOURCE_CONFIG:-}
[[ "$SOURCE_CHECKPOINT" == /* ]] || fail "$MODEL_LABEL checkpoint input must be an absolute path"
[[ "$SOURCE_CONFIG" == /* ]] || fail "$MODEL_LABEL config input must be an absolute path"
require_regular_file "$SOURCE_CHECKPOINT"
require_regular_file "$SOURCE_CONFIG"

repo_root=$(realpath -e "$SCRIPT_DIR/..")
checkout_revision=$(git -C "$repo_root" rev-parse HEAD)
run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation prepare \
    --profile "release-$(basename "$MODEL_ROOT")" --engine host --revision "$checkout_revision" --output release.json)
work="$run/inputs"
umask 077
candidate="$work/release"
release_transaction=staging

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
        case "$release_transaction" in
            staging) ;;
            predecessor_saved)
                mv --no-copy "$OLD" "$RELEASE"
                printf 'restored previous %s release: %s\n' "$MODEL_LABEL" "$RELEASE" >&2
                ;;
            release_installation_started)
                if [[ -e "$RELEASE" || -L "$RELEASE" ]]; then
                    rm -rf --one-file-system "$RELEASE"
                fi
                if [[ -d "$OLD" ]]; then
                    mv --no-copy "$OLD" "$RELEASE"
                    printf 'restored previous %s release: %s\n' "$MODEL_LABEL" "$RELEASE" >&2
                fi
                ;;
            committed) ;;
        esac
    fi
    exit "$status"
}
trap cleanup EXIT
[[ $(stat -c %d "$work") == $(stat -c %d "$RUNNER_ROOT") ]] || fail 'Cannot publish the release atomically: tmp and the runner must share a filesystem.'

mkdir -m 0755 "$candidate"
cp -- "$SOURCE_CHECKPOINT" "$candidate/checkpoint.pt"
cp -- "$SOURCE_CONFIG" "$candidate/config.yaml"
chmod 0644 "$candidate/checkpoint.pt" "$candidate/config.yaml"
cmp -s -- "$SOURCE_CHECKPOINT" "$candidate/checkpoint.pt" ||
    fail "$MODEL_LABEL checkpoint changed while its release snapshot was copied"
cmp -s -- "$SOURCE_CONFIG" "$candidate/config.yaml" ||
    fail "$MODEL_LABEL config changed while its release snapshot was copied"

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
    fail "invalid $MODEL_LABEL release directory: $RELEASE"
if [[ -d "$RELEASE" && -d "$OLD" ]]; then
    # A complete release plus OLD means installation committed before cleanup.
    # Its own exact manifest proves OLD is no longer rollback authority.
    check_release_content
    rm -rf --one-file-system "$OLD"
elif [[ ! -e "$RELEASE" && -d "$OLD" ]]; then
    mv --no-copy "$OLD" "$RELEASE"
    printf 'restored interrupted %s release: %s\n' "$MODEL_LABEL" "$RELEASE" >&2
elif [[ -e "$OLD" || -L "$OLD" ]]; then
    fail "invalid $MODEL_LABEL release rollback path: $OLD"
fi
# No running component reads this mutable checkout: runner image construction
# requires a clean committed revision and captures that Git object. These two
# renames therefore own interruption recovery for an authored release update,
# not live-reader availability.
if [[ -d "$RELEASE" ]]; then
    mv --no-copy "$RELEASE" "$OLD"
    release_transaction=predecessor_saved
fi
# Record rollback ownership before the rename because mv may install the
# candidate and still report failure.
release_transaction=release_installation_started
mv --no-copy "$candidate" "$RELEASE"
check_release_content
# Verification commits the new release. Cleanup may leave OLD for operator
# review, but it must never roll back to predecessor data that cleanup touched.
release_transaction=committed
rm -rf --one-file-system "$OLD" ||
    fail "could not remove previous $MODEL_LABEL release: $OLD"
digest=$(sha256sum "$RELEASE/artifacts.sha256")
printf '{"manifest_sha256":"%s"}\n' "${digest%% *}" > "$run/release.json"
python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" complete "$run"
trap - EXIT
printf 'wrote %s release from %s\n' "$MODEL_LABEL" "$SOURCE_CHECKPOINT"
