#!/usr/bin/env bash
# Bind E02's operator inputs and scientific resource inventory to the shared
# checkpoint-release transaction.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

[[ $# -eq 1 && ( "$1" == --check || "$1" == --write ) ]] || {
    printf 'usage: %s --check|--write\n' "$0" >&2
    exit 2
}
if [[ "$1" == --write ]]; then
    [[ "${E02_CHECKPOINT_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'E02_CHECKPOINT must be set on the make command line' >&2
        exit 2
    }
    [[ "${E02_CONFIG_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'E02_CONFIG must be set on the make command line' >&2
        exit 2
    }
fi

export CHECKPOINT_RELEASE_MODEL_LABEL=E02
export CHECKPOINT_RELEASE_MODEL_ROOT="$MODEL_ROOT"
export CHECKPOINT_RELEASE_SOURCE_CHECKPOINT=${E02_CHECKPOINT_INPUT:-}
export CHECKPOINT_RELEASE_SOURCE_CONFIG=${E02_CONFIG_INPUT:-}

exec /bin/bash "$REPO_ROOT/scripts/render-checkpoint-release.sh" "$@"
