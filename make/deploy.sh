#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/deployment.sh"
deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}
deployment_admit() {
    local rendered=$2 run=$3 runner
    local -a images runners
    deployment_plan python3 -B -m make.deployment images "$rendered" "$run/inputs"
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/image-facts.json" "${images[@]}"
    deployment_plan python3 -B -m make.deployment probes "$rendered" "$run/inputs/image-facts.json" "$run/inputs"
    deployment_probe config
    deployment_probe contracts
    mapfile -d '' -t runners < "$run/inputs/runners.argv"
    for runner in "${runners[@]}"; do deployment_probe "$runner"; done
    deployment_plan python3 -B -m make.deployment contracts "$rendered" "$run/logs"
}
deployment_run "$root" "$@"
