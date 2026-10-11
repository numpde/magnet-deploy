#!/usr/bin/env bash
# Adapt E02's release wrapper: G01 owns its input names and resource inventory;
# the shared publisher retains checkpoint/config copying and recovery semantics.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

if [[ "${1:-}" == --write ]]; then
    [[ "${G01_CHECKPOINT_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'Cannot write the G01 release: set G01_CHECKPOINT on the make command line.' >&2
        exit 2
    }
    [[ "${G01_CONFIG_INPUT_ORIGIN:-}" == 'command line' ]] || {
        printf '%s\n' 'Cannot write the G01 release: set G01_CONFIG on the make command line.' >&2
        exit 2
    }
fi

export CHECKPOINT_RELEASE_MODEL_LABEL=G01
export CHECKPOINT_RELEASE_MODEL_ROOT="$MODEL_ROOT"
export CHECKPOINT_RELEASE_SOURCE_CHECKPOINT=${G01_CHECKPOINT_INPUT:-}
export CHECKPOINT_RELEASE_SOURCE_CONFIG=${G01_CONFIG_INPUT:-}

exec /bin/bash "$REPO_ROOT/scripts/render-checkpoint-release.sh" "$@"
