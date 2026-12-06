#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"
deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}
deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4 revision=$5 runner
    local -a images runners
    deployment_plan docker --host "$endpoint" compose --env-file /dev/null --project-directory "$root" \
        -f "$root/compose/images.yaml" config --no-path-resolution --format json > "$run/inputs/image-declarations.json"
    deployment_plan python3 -B -m make.deployment select "$root" "$rendered" "$run/inputs/image-declarations.json" "$endpoint" "$run/inputs"
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/images.jsonl" "${images[@]}"
    deployment_plan python3 -B -m make.deployment probes "$rendered" "$run/inputs/images.jsonl" "$run/inputs"
    deployment_probe config
    deployment_probe contracts
    mapfile -d '' -t runners < "$run/inputs/runners.argv"
    for runner in "${runners[@]}"; do deployment_probe "$runner"; done
    deployment_plan python3 -B -m make.deployment contracts "$run/inputs" "$run/logs"
}
deployment_run "$root" "$@"
