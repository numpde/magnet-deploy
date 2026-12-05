#!/usr/bin/env bash
# Exercise GNU Make's literal G01 path handoff through the real wrapper and
# publisher, using synthetic artifacts rather than the serving checkpoint.
set -euo pipefail
export LC_ALL=C

REPO_ROOT=$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")
work=$(mktemp -d)
readonly REPO_ROOT work
readonly fixture="$work/repository"

cleanup() {
    local status=$?
    trap - EXIT
    if ! rm -rf -- "$work"; then
        printf '%s\n' 'Cannot finish the G01 release-input check: its temporary fixture could not be removed.' >&2
        if (( status == 0 )); then status=2; fi
    fi
    exit "$status"
}
trap cleanup EXIT

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly model=models/g_01_nmr_forward
mkdir -p "$fixture/scripts" "$fixture/dependencies" "$fixture/containers/test" "$fixture/$model/runner"
cp -- "$REPO_ROOT/Makefile" "$fixture/"
cp -a -- "$REPO_ROOT/make" "$fixture/make"
cp -- "$REPO_ROOT/dependencies/provider-core-api.lock" \
    "$REPO_ROOT/dependencies/provider-core-release.json" "$fixture/dependencies/"
cp -- "$REPO_ROOT/scripts/render-checkpoint-release.sh" "$fixture/scripts/"
cp -- "$REPO_ROOT/$model/render_release.sh" "$fixture/$model/"
cp -- "$REPO_ROOT/$model/runner/release-resource.paths" "$fixture/$model/runner/"
while IFS= read -r resource; do
    mkdir -p "$fixture/$model/${resource%/*}"
    cp -- "$REPO_ROOT/$model/$resource" "$fixture/$model/$resource"
done < "$REPO_ROOT/$model/runner/release-resource.paths"

git -C "$fixture" init -q
git -C "$fixture" -c user.name="Scientific fixture" -c user.email=fixture@example.invalid commit --allow-empty -qm "Scientific fixture"

# A surrounding Make invocation must not change the fixture's input origins.
fixture_make() {
    env -u MAKEFLAGS -u MFLAGS -u MAKEOVERRIDES -u G01_CHECKPOINT -u G01_CONFIG \
        make --no-print-directory -C "$fixture" "$@"
}

readonly checkpoint="$work/checkpoint.pt"
readonly config="$work/config.yaml"
readonly literal_checkpoint="$work/checkpoint space "'$token $(shell touch expanded_checkpoint).pt'
readonly literal_config="$work/config space "'$token $(shell touch expanded_config).yaml'
printf '%s\n' 'synthetic checkpoint' > "$checkpoint"
printf '%s\n' 'synthetic config' > "$config"
cp -- "$checkpoint" "$literal_checkpoint"
cp -- "$config" "$literal_config"
readonly release="$fixture/$model/runner/release"

for missing in CHECKPOINT CONFIG; do
    if [[ "$missing" == CHECKPOINT ]]; then
        environment_input="G01_CHECKPOINT=$checkpoint"
        other_input="G01_CONFIG=$config"
    else
        environment_input="G01_CONFIG=$config"
        other_input="G01_CHECKPOINT=$checkpoint"
    fi
    status=0
    env -u MAKEFLAGS -u MFLAGS -u MAKEOVERRIDES -u G01_CHECKPOINT -u G01_CONFIG \
        "$environment_input" make --no-print-directory -C "$fixture" \
        g01-release/write "$other_input" > "$work/output" 2> "$work/diagnostic" || status=$?
    [[ "$status" == 2 ]] || fail "Cannot verify G01 release inputs: environment-only G01_$missing was not rejected."
    grep -Fq 'Cannot write the G01 release' "$work/diagnostic" && \
        grep -Fq "G01_$missing on the make command line" "$work/diagnostic" ||
        fail "Cannot verify G01 release inputs: the rejection did not identify G01_$missing and its required origin."
    [[ ! -e "$release" && ! -e "$release.old" ]] ||
        fail 'Cannot verify G01 release inputs: rejecting an environment-only input changed publication state.'
done

# Hashes alone cannot detect rewriting identical bytes. Inodes, mtimes, modes
# and path inventory also remain unchanged during the no-write check.
release_snapshot() {
    find "$release" -printf '%P %y %i %T@ %m\n' | sort
    sha256sum "$release/artifacts.sha256" "$release/checkpoint.pt" "$release/config.yaml"
}

for literal_input in CHECKPOINT CONFIG; do
    selected_checkpoint=$checkpoint
    selected_config=$config
    if [[ "$literal_input" == CHECKPOINT ]]; then
        selected_checkpoint=$literal_checkpoint
    else
        selected_config=$literal_config
    fi
    fixture_make g01-release/write \
        "G01_CHECKPOINT=$selected_checkpoint" "G01_CONFIG=$selected_config" > "$work/output"
    [[ ! -e "$fixture/expanded_checkpoint" && ! -e "$fixture/expanded_config" ]] ||
        fail "Cannot verify G01 release inputs: GNU Make executed literal G01_$literal_input syntax."
    cmp -s -- "$selected_checkpoint" "$release/checkpoint.pt" && \
        cmp -s -- "$selected_config" "$release/config.yaml" ||
        fail "Cannot verify G01 release inputs: literal G01_$literal_input did not reach the publisher unchanged."
    release_snapshot > "$work/before"
    fixture_make g01-release/check > "$work/output"
    release_snapshot > "$work/after"
    cmp -s -- "$work/before" "$work/after" ||
        fail 'Cannot verify G01 release inputs: the no-write check changed release files or metadata.'
done
printf '%s\n' 'G01 release input capture and no-write check OK'
