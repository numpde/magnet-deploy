#!/usr/bin/env bash
# The model wrapper owns revision/manifest identities; shared owners capture
# source, hold the checkout lease, join commands and publish the operation.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ $# == 1 ]] || { printf '%s\n' 'Supply one scientific action: --check or --write.' >&2; exit 2; }
case $1 in --check|--write|--check-installed) ;; *) exit 2 ;; esac
export MAGNET_DIR=${MAGNET_DIR:-${HOME:?}/repos/magnet}
export PYTHONPATH=$root:${HUB_RELEASE_ROOT:?Run through make}
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
lease=()
if [[ $1 == --write ]]; then lease=(--exclusive); fi
operation_begin --host "${lease[@]}" "$root" prepare "closure-${MAGNET_CLOSURE_MODEL_LABEL:?}" closure.json
operation_call --controller 'prepare scientific closure' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -B -m make.closure prepare "$operation_record_run" -- "$1"
if [[ $1 == --write ]]; then
    operation_call --controller --effect 'publish scientific closure' untimed stdio \
        python3 -B -m make.closure publish "$operation_record_run" -- "$1"
    operation_effect_pending=false
fi
