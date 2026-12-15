#!/usr/bin/env bash
# The selected deployment supplies the runners; their existing scientific
# checks run in isolated projects owned by the shared operation lifecycle.
set -euo pipefail
[[ $# == 2 ]] || exit 2
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
endpoint=$1 deployment=$2
bundle=${HUB_RELEASE_ROOT:?Run through make}
export NMR_SELECTED_DOCKER_ENDPOINT=$endpoint
source "$bundle/tools/container_operation.sh"
source "$bundle/tools/image_build.sh"
operation_begin --exclusive "$root" test "$deployment/model" tests.json
run=$operation_record_run
operation_call --controller 'capture Magnet scientific checks' untimed stdio \
    bash -c 'trap "" HUP INT TERM; umask 022; exec "$@"' bash \
    python3 -I -S -B "$bundle/hub/image_build.py" source "$root" "$run"
source_root=$run/inputs/repository
export HUB_RELEASE_ROOT=$run/inputs/hub PYTHONPATH=$source_root:$run/inputs/hub
operation_call 'select Magnet scientific deployment' 30 stdio python3 -B -m make.deployment \
    compose "$source_root" "$deployment" "$run/inputs/compose.argv"
mapfile -d '' -t composition < "$run/inputs/compose.argv"
operation_call 'render Magnet scientific deployment' 30 stdio "${engine[@]}" "${composition[@]}" config --format json \
    > "$run/inputs/rendered.json"
image_select_deployment
operation_call 'plan installed Magnet scientific checks' 30 stdio python3 -B -m make.model \
    plan "$run" --source "$source_root"
mapfile -d '' -t roles < "$run/inputs/model-roles.argv"
sequence=0
for role in "${roles[@]}"; do
    phase=$run/inputs/model/$role
    mapfile -d '' -t rendering < "$phase/render.argv"
    operation_call "render $role scientific check" 30 stdio env \
        RUNNER_CHECK_IMAGE_REF="${rendering[1]}" IMAGE_PLATFORM="${rendering[2]}" \
        "${engine[@]}" "${composition[@]}" -f "${rendering[0]}" config --format json \
        > "$phase/rendered.json"
    operation_call "isolate $role scientific check" 30 stdio python3 -B -m make.model \
        isolate "$run" --source "$source_root" --role "$role"
    sequence=$((sequence + 1))
    project=magnet-model-${operation_directory##*.}-$sequence
    project=${project,,}
    check_compose=("${engine[@]}" compose --project-name "$project" --project-directory "$source_root" \
        --env-file /dev/null -f "$phase/compose.json")
    operation_compose_begin "$project" "${check_compose[@]}"
    operation_call --effect "start isolated $role" untimed stdio "${check_compose[@]}" up \
        -d --no-build --pull never "$role"
    operation_call "observe isolated $role" 30 stdio "${check_compose[@]}" ps --all --quiet "$role" \
        > "$phase/runner.ids"
    mapfile -t runner_ids < "$phase/runner.ids"
    [[ ${#runner_ids[@]} == 1 ]] || exit 2
    operation_metadata "$phase/runner.state" inspect --format '{{.State.Running}}' "${runner_ids[0]}"
    cmp -s "$phase/runner.state" <(printf 'true\n')
    operation_effect_pending=false
    status=0
    operation_call --effect "$role scientific operations" untimed stdio "${check_compose[@]}" run \
        -T --no-deps --pull never --name "$project-check" provider-check || status=$?
    operation_metadata "$phase/client.state" inspect --format '{{.State.Running}} {{.State.ExitCode}}' "$project-check"
    cmp -s "$phase/client.state" <(printf 'false %s\n' "$status")
    operation_effect_pending=false
    operation_call "retain $role scientific evidence" 30 stdio "${check_compose[@]}" logs --no-color \
        > "$run/logs/$role.log" 2>&1
    operation_compose_finish
    [[ $status == 0 ]] || exit "$status"
done
operation_call 'record qualified Magnet images' 30 stdio python3 -B -m make.model result "$run"
