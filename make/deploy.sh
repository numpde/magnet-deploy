#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "$root/make/bootstrap/acquisition/tools/deployment.sh"
deployment_compose_argv() {
    deployment_plan python3 -B -m make.deployment compose "$1" "$2" "$3"
}
deployment_admit() {
    local root=$1 rendered=$2 run=$3 endpoint=$4 revision=$5 index
    deployment_plan python3 -B -m make.deployment image-queries "$rendered" "$revision" "$run/inputs"
    local -a images input_command
    mapfile -d '' -t images < "$run/inputs/images.argv"
    deployment_images "$run/inputs/images.jsonl" "${images[@]}"
    for index in "${!images[@]}"; do
        mapfile -d '' -t input_command < "$run/inputs/image-$index.argv"
        deployment_plan "${input_command[@]}" > "$run/inputs/image-$index.input-id"
    done
    deployment_plan python3 -B -m make.deployment image-admission "$rendered" "$run/inputs/images.jsonl" "$run/inputs"
    deployment_plan python3 -B -m make.deployment provider-probe "$rendered" "$run/inputs/images.jsonl" "$run/inputs/config"
    deployment_probe config
}

deployment_run "$root" "$@"
