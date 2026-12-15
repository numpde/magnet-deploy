#!/usr/bin/env bash
# Domain publication retains checkpoint/config recovery; the shared operation
# owns its lease, native command lifetime and result publication.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ $# == 1 ]] || { printf '%s\n' 'Supply one scientific action: --check or --write.' >&2; exit 2; }
case $1 in --check|--write) ;; *) exit 2 ;; esac
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
lease=()
if [[ $1 == --write ]]; then lease=(--exclusive); fi
operation_begin --host "${lease[@]}" "$root" prepare "release-${CHECKPOINT_RELEASE_MODEL_LABEL:?}" release.json
export CHECKPOINT_REPOSITORY_ROOT=$root CHECKPOINT_OPERATION_RUN=$operation_record_run
if [[ $1 == --write ]]; then
    operation_call --controller 'capture scientific checkpoint inputs' untimed stdio \
        bash "$root/make/checkpoint_release.sh" --prepare
    operation_call --controller --effect 'publish scientific checkpoint' untimed stdio \
        bash "$root/make/checkpoint_release.sh" --publish
    operation_effect_pending=false
else
    operation_call --controller 'verify scientific checkpoint' untimed stdio \
        bash "$root/make/checkpoint_release.sh" "$1"
fi
