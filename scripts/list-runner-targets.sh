#!/usr/bin/env bash
set -euo pipefail

export LC_ALL=C
shopt -s dotglob nullglob

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly models_root="$repo_root/models"
[[ -d "$models_root" && ! -L "$models_root" ]] ||
    fail "expected a non-symlink models directory: $models_root"

declare -a pairs=()
for model_root in "$models_root"/*; do
    runner_root="$model_root/runner"
    [[ -e "$runner_root" || -L "$runner_root" ]] || continue
    [[ -d "$model_root" && ! -L "$model_root" ]] ||
        fail "expected a non-symlink model directory: $model_root"
    [[ -d "$runner_root" && ! -L "$runner_root" ]] ||
        fail "expected a non-symlink runner directory: $runner_root"

    runner="${model_root##*/}"
    [[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
        fail "runner directory name must match ^[a-z0-9][a-z0-9_]*$: $runner"
    [[ -f "$runner_root/pyproject.toml" && ! -L "$runner_root/pyproject.toml" ]] ||
        fail "expected a regular non-symlink runner intent: $runner_root/pyproject.toml"

    targets_root="$runner_root/targets"
    [[ -d "$targets_root" && ! -L "$targets_root" ]] ||
        fail "expected a non-symlink runner targets directory: $targets_root"
    target_roots=("$targets_root"/*)
    ((${#target_roots[@]} > 0)) || fail "runner has no target declarations: $runner"

    for target_root in "${target_roots[@]}"; do
        [[ -d "$target_root" && ! -L "$target_root" ]] ||
            fail "expected a non-symlink runner target directory: $target_root"
        target="${target_root##*/}"
        [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
            fail "target directory name must match ^[a-z0-9][a-z0-9_-]*$: $target"
        for required in Dockerfile.lock Dockerfile.lock.dockerignore; do
            [[ -f "$target_root/$required" && ! -L "$target_root/$required" ]] ||
                fail "expected a regular non-symlink target file: $target_root/$required"
        done
        pairs+=("RUNNER=$runner TARGET=$target")
    done
done

((${#pairs[@]} > 0)) || fail 'no runner target declarations found'
# Validate the complete inventory before emitting any plausible selector pair.
printf '%s\n' "${pairs[@]}"
