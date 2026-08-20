#!/usr/bin/env bash
# Bind E01's operator inputs and scientific resource inventory to the shared
# checkpoint-release transaction.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

[[ $# -eq 1 && ( "$1" == --check || "$1" == --write ) ]] || {
    printf 'usage: %s --check|--write\n' "$0" >&2
    exit 2
}
if [[ "$1" == --write ]]; then
    [[ "${E01_CHECKPOINT_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'E01_CHECKPOINT must be set on the make command line' >&2
        exit 2
    }
    [[ "${E01_CONFIG_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'E01_CONFIG must be set on the make command line' >&2
        exit 2
    }
fi

export CHECKPOINT_RELEASE_MODEL_LABEL=E01
export CHECKPOINT_RELEASE_MODEL_ROOT="$MODEL_ROOT"
export CHECKPOINT_RELEASE_SOURCE_CHECKPOINT=${E01_CHECKPOINT_INPUT:-}
export CHECKPOINT_RELEASE_SOURCE_CONFIG=${E01_CONFIG_INPUT:-}

exec /bin/bash "$REPO_ROOT/scripts/render-checkpoint-release.sh" "$@"
