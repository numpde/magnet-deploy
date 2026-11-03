#!/usr/bin/env bash
set -euo pipefail

source scripts/operator-input.sh
source scripts/container-identity-probe.sh
runner_selection='' target_selection='' wheelhouse='' interface=''
worker_identity='' worker_uid='' worker_gid=''
inventory=$(scripts/list-runner-targets.sh)
declare -A seen_runners=() seen_targets=()
runner_choices=(all)
while read -r runner_entry target_entry; do
    candidate=${runner_entry#RUNNER=}
    if [[ ! -v "seen_runners[$candidate]" ]]; then
        seen_runners[$candidate]=1
        runner_choices+=("$candidate")
    fi
done <<< "$inventory"
resolve_operator_input runner_selection RUNNER "${RUNNER_INPUT_ORIGIN:-undefined}" "${RUNNER_INPUT:-}" "${runner_choices[@]}"
target_choices=(all)
eligible_pairs=()
while read -r runner_entry target_entry; do
    [[ "$runner_selection" == all || "${runner_entry#RUNNER=}" == "$runner_selection" ]] || continue
    eligible_pairs+=("$runner_entry $target_entry")
    candidate=${target_entry#TARGET=}
    if [[ ! -v "seen_targets[$candidate]" ]]; then
        seen_targets[$candidate]=1
        target_choices+=("$candidate")
    fi
done <<< "$inventory"
((${#eligible_pairs[@]} > 0)) || { printf '%s\n' 'Cannot select package runners: choose a declared RUNNER or all.' >&2; exit 2; }
resolve_operator_input target_selection TARGET "${TARGET_INPUT_ORIGIN:-undefined}" "${TARGET_INPUT:-}" "${target_choices[@]}"
selected_pairs=()
for pair in "${eligible_pairs[@]}"; do
    if [[ "$target_selection" == all || "${pair##*TARGET=}" == "$target_selection" ]]; then
        selected_pairs+=("$pair")
    fi
done
((${#selected_pairs[@]} > 0)) || { printf '%s\n' 'Cannot populate WHEELHOUSE: no declared runner/target pair matches the selection.' >&2; exit 2; }
resolve_wheelhouse_input wheelhouse
[[ $(id -u) != 0 && $(id -g) != 0 ]] || {
    printf '%s\n' 'Cannot download wheels as host UID or GID 0; use the ordinary operator account.' >&2
    exit 2
}
repo_root=$(pwd -P)
[[ "$wheelhouse" != / ]] || { printf '%s\n' 'Cannot use the filesystem root as WHEELHOUSE; select a cache directory to limit worker access.' >&2; exit 2; }
case "$repo_root/" in
    "$wheelhouse/"*) printf '%s\n' 'Cannot use the repository root or its ancestors as WHEELHOUSE; select a cache subdirectory to limit the files exposed to the download worker.' >&2; exit 2 ;;
esac
case "$wheelhouse" in
    *','*|*$'\n'*|*$'\r'*) printf '%s\n' 'Cannot mount WHEELHOUSE: this download lane requires a path without commas or line breaks.' >&2; exit 2 ;;
esac

docker() { timeout 30s docker --host "$DOCKER_HOST" "$@"; }

reconcile_wheelhouse_identity_probe() (
    [[ $# -eq 5 ]] || return 2
    local deployment=$1 project=$2 name=$3 operation=$4 purpose=$5
    local record status=0
    record="$(docker ps -a --no-trunc --filter "name=^/$name$" \
        --format '{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "io.magnet.operation"}}')" || status=$?
    (( status == 0 )) || {
        printf 'Cannot reconcile %s: Docker could not inspect reserved container %s. No wheel download was started.\n' "$purpose" "$name" >&2
        exit 2
    }
    [[ -n "$record" ]] || return 0
    local container_id observed_name observed_project service oneoff checkout
    local observed_deployment observed_operation extra
    IFS=$'\t' read -r container_id observed_name observed_project service \
        oneoff checkout observed_deployment observed_operation extra <<< "$record"
    [[ "$record" != *$'\n'* && "$container_id" =~ ^[0-9a-f]{64}$ && \
        "$observed_name" == "$name" && "$observed_project" == "$project" && \
        "$service" == wheelhouse && "$oneoff" == True && \
        "$checkout" == "$repo_root" && "$observed_deployment" == "$deployment" && \
        "$observed_operation" == "$operation" && -z "${extra:-}" ]] || {
        printf 'Cannot reconcile %s: reserved container name %s is occupied by foreign or malformed state. No container was removed.\n' "$purpose" "$name" >&2
        exit 2
    }
    docker rm -f "$container_id" >/dev/null || {
        printf 'Cannot reconcile %s: exact probe container %s could not be removed. No wheel download was started.\n' "$purpose" "$name" >&2
        exit 2
    }
    local remaining
    remaining="$(docker ps -aq --no-trunc --filter "name=^/$name$")" || status=$?
    [[ "$status" == 0 && -z "$remaining" ]] || {
        printf 'Cannot reconcile %s: probe container %s remains or its removal could not be confirmed. No wheel download was started.\n' "$purpose" "$name" >&2
        exit 2
    }
)
mkdir -p -- "$wheelhouse"
operator_uid=$(id -u)
operator_gid=$(id -g)
[[ "$(stat -Lc '%u:%g' -- "$wheelhouse")" == "$operator_uid:$operator_gid" ]] || {
    printf '%s\n' 'Cannot use WHEELHOUSE: the pool directory must be owned by the selected operator UID and GID.' >&2
    exit 2
}
chmod 0755 -- "$wheelhouse" || {
    printf '%s\n' 'Cannot prepare WHEELHOUSE: package readers need directory traversal access.' >&2
    exit 2
}
shopt -s nullglob
for pooled_file in "$wheelhouse/"*.whl "$wheelhouse/"*.tar.gz; do
    [[ ! -L "$pooled_file" && -f "$pooled_file" ]] || {
        printf '%s\n' 'Cannot prepare WHEELHOUSE: a package entry is not a regular file.' >&2
        exit 2
    }
    [[ "$(stat -Lc '%u' -- "$pooled_file")" == "$operator_uid" && -r "$pooled_file" ]] || {
        printf '%s\n' 'Cannot prepare WHEELHOUSE: each existing package file must be owned and readable by the selected operator.' >&2
        exit 2
    }
done
inputs=''
container=''
client_pid=''
token='' container_name=''
create_attempted=0
cleanup() {
    local status=$? retirement_error='' directory
    trap - EXIT
    trap '' HUP INT TERM
    if [[ -n "$client_pid" ]]; then
        kill -TERM -- "-$client_pid" 2>/dev/null || :
        kill -TERM "$client_pid" 2>/dev/null || :
    fi
    if (( create_attempted )) && [[ -z "$container" ]]; then
        if ! container=$(docker ps -aq --no-trunc --filter "label=io.magnet.wheel-download=$token"); then
            retirement_error='Engine ownership inspection failed'
        elif [[ -n "$container" && ! "$container" =~ ^[0-9a-f]{64}$ ]]; then
            retirement_error='Engine did not identify one owned container'
        elif [[ -z "$container" ]]; then
            retirement_error='the creation reply was not confirmed'
        fi
    fi
    if [[ -n "$container" && -z "$retirement_error" ]]; then
        if (( status != 0 )); then
            docker logs --tail 100 "$container" >&2 || \
                printf '%s\n' 'Final wheel download logs could not be read; attempting owned container removal.' >&2
        fi
        docker rm --force "$container" >/dev/null || retirement_error='exact container removal failed'
    fi
    if [[ -n "$client_pid" ]]; then
        # Bound the local attachment separately from the Engine container.
        local attempts
        for ((attempts=0; attempts<50; attempts++)); do
            kill -0 -- "-$client_pid" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 -- "-$client_pid" 2>/dev/null; then
            kill -KILL -- "-$client_pid" 2>/dev/null || :
            for ((attempts=0; attempts<20; attempts++)); do
                kill -0 -- "-$client_pid" 2>/dev/null || break
                sleep 0.1
            done
        fi
        if kill -0 -- "-$client_pid" 2>/dev/null || kill -0 "$client_pid" 2>/dev/null; then
            retirement_error="${retirement_error:+$retirement_error; }local Docker client processes have not retired"
        else
            wait "$client_pid" 2>/dev/null || :
        fi
    fi
    if [[ -n "$retirement_error" ]]; then
        printf 'Cannot confirm retirement of wheel download %s: %s. Input directory %q was retained; WHEELHOUSE may have changed.\n' \
            "$container_name" "$retirement_error" "$inputs" >&2
        (( status != 0 )) || status=1
    else
        for directory in "$inputs"; do
            [[ -n "$directory" ]] || continue
            if ! rm -rf -- "$directory"; then
                printf 'Cannot confirm removal of private wheel-download directory %q.\n' "$directory" >&2
                (( status != 0 )) || status=1
            fi
        done
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
for selection in common "${selected_pairs[@]}"; do
    token=$(cat /proc/sys/kernel/random/uuid)
    container_name="magnet-wheels-$token"
    inputs=$(mktemp -d)
    if [[ "$selection" == common ]]; then
        mode=common
        label='common provider/test dependencies'
        cp requirements.lock "$inputs/requirements.lock"
        cp containers/provider/Dockerfile "$inputs/Dockerfile"
        python_declaration="$inputs/Dockerfile"
    else
        mode=native
        read -r runner_entry target_entry <<< "$selection"
        runner=${runner_entry#RUNNER=}
        target=${target_entry#TARGET=}
        label="$runner on $target"
        cp "models/$runner/runner/targets/$target/requirements.lock" "$inputs/requirements.lock"
        cp "models/$runner/runner/targets/$target/Dockerfile.lock" "$inputs/Dockerfile.lock"
        cp "models/$runner/runner/build-requirements.lock" "$inputs/"
        cp containers/runner-lock/torch-sources.json "$inputs/"
        python_declaration="$inputs/Dockerfile.lock"
    fi
    printf 'Preparing %s.\n' "$label"
    if [[ "$mode" == native ]]; then
        cp provider-core-native-install.lock "$inputs/"
    else
        cp provider-core-install.lock "$inputs/"
    fi
    cp provider-core-release.json "$inputs/"
    cp scripts/acquire-wheelhouse-tool.py scripts/provider-wheel-report.py wheelhouse-tool-release.json "$inputs/"
    cp scripts/stage-wheels.py "$inputs/"
    cp scripts/download-wheels.py "$inputs/"
    cp scripts/wheelhouse-proxy.py "$inputs/"
    image=$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$python_declaration")
    [[ "$image" =~ ^docker.io/library/python:[a-zA-Z0-9.-]+@sha256:[0-9a-f]{64}$ ]] || {
        printf '%s\n' 'Cannot download packages: the selected Dockerfile must name one Python base image by SHA-256 digest.' >&2
        exit 2
    }
    if [[ -z "$worker_identity" ]]; then
        scope=$(printf '%s' "$wheelhouse" | sha256sum | cut -c1-24)
        project="magnet-wheelhouse-$scope"
        worker_identity="$(selected_engine_container_identity_map \
            "$image" "$project-input-identity" "$project" wheelhouse \
            "wheelhouse-$scope" wheelhouse-identity "$repo_root" \
            "$operator_uid" "$operator_gid" 0 0 \
            scripts/provider-container-id-map.py 'wheelhouse acquisition' \
            'No wheel download was started.' \
            'Rerun make packages/wheelhouse with the same WHEELHOUSE selection to reconcile it.' \
            reconcile_wheelhouse_identity_probe)" || exit $?
        IFS=$'\t' read -r worker_uid worker_gid _provider_uid _provider_gid <<< "$worker_identity"
        [[ "$worker_uid" =~ ^(0|[1-9][0-9]*)$ && \
            "$worker_gid" =~ ^(0|[1-9][0-9]*)$ ]] || {
            printf '%s\n' 'Cannot download wheels: the selected engine returned an invalid operator UID/GID mapping.' >&2
            exit 2
        }
    fi
    phase=check
    acquired=0
    while :; do
    network_arguments=(--network none)
    pool_mount="type=bind,src=$wheelhouse,dst=/pool,readonly"
    if [[ "$phase" == acquire ]]; then
        if [[ -z "$interface" ]]; then
            resolve_network_interface interface
        fi
        network_arguments=(--network bridge)
        pool_mount="type=bind,src=$wheelhouse,dst=/pool"
        if [[ "$interface" != system ]]; then
            resolver=/run/systemd/resolve/resolv.conf
            [[ -r "$resolver" ]] || resolver=/etc/resolv.conf
            network_arguments=(--network host --mount "type=bind,src=$resolver,dst=/run/systemd/resolve/resolv.conf,readonly")
        fi
    fi
    create_attempted=1
    container=$(docker create --pull never --platform linux/amd64 "${network_arguments[@]}" \
        --name "$container_name" --init \
        --label "io.magnet.wheel-download=$token" \
        --env HTTP_PROXY= --env HTTPS_PROXY= --env FTP_PROXY= --env ALL_PROXY= --env NO_PROXY= \
        --env http_proxy= --env https_proxy= --env ftp_proxy= --env all_proxy= --env no_proxy= \
        --env TMPDIR=/tmp \
        --read-only --user "$worker_uid:$worker_gid" --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 64 --cpus 2 \
        --memory 2g --memory-swap 2g --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m \
        --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 \
        --mount "type=bind,src=$inputs,dst=/input,readonly" \
        --mount "$pool_mount" \
        "$image" python -I /input/download-wheels.py "$interface" "$mode" "$phase")
    [[ "$container" =~ ^[0-9a-f]{64}$ ]] || {
        printf '%s\n' 'Cannot identify the wheel download container; WHEELHOUSE may have changed and its package files must be checked against their locks.' >&2
        container=''
        exit 2
    }
    client_status=0
    setsid timeout --signal=TERM --kill-after=5s 6h docker --host "$DOCKER_HOST" start --attach "$container" &
    client_pid=$!
    wait "$client_pid" || client_status=$?
    if kill -0 -- "-$client_pid" 2>/dev/null; then
        printf 'Cannot complete %s: the attached Docker client exited while local client processes remain. Worker retirement is unconfirmed.\n' "$label" >&2
        exit 1
    fi
    client_pid=''
    if (( client_status != 0 )) && ! [[ "$phase" == check && "$client_status" == 3 ]]; then
        printf 'Cannot complete %s: the attached Docker client exited with status %s.\n' "$label" "$client_status" >&2
        if [[ "$phase" == acquire ]]; then
            printf '%s\n' 'WHEELHOUSE may contain completed or partial downloads; check package hashes before an offline build.' >&2
        fi
        exit "$client_status"
    fi
    status=$(docker wait "$container")
    [[ "$status" == "$client_status" ]] || {
        printf 'Cannot complete %s: the worker and client returned different statuses; its result is unconfirmed.\n' "$label" >&2
        exit 1
    }
    docker rm --force "$container" >/dev/null
    container=''
    create_attempted=0
    if [[ "$phase" == check && "$status" == 3 ]]; then
        (( acquired == 0 )) || {
            printf 'Cannot complete %s: locked packages are still missing after acquisition; no further download was started.\n' "$label" >&2
            exit 1
        }
        phase=acquire
        continue
    fi
    [[ "$status" == 0 ]] || {
        printf '%s\n' 'Wheel download failed. WHEELHOUSE may contain completed or partial downloads; its package files must pass the lock hashes before an offline build. Rerun acquisition to repair missing or mismatched files.' >&2
        exit 1
    }
    if [[ "$phase" == acquire ]]; then
        acquired=1
        phase=check
        continue
    fi
    break
    done
    rm -rf -- "$inputs"
    inputs=''
    printf 'Packages for %s are available in WHEELHOUSE.\n' "$label"
done
printf '%s\n' 'Common dependencies and all selected runner/target pairs are prepared. Image builds select and verify their inputs offline.'
printf '%s\n' 'Next commands:'
printf '  make test-image/base/build WHEELHOUSE=%q\n' "$wheelhouse"
printf '  make provider/image/build WHEELHOUSE=%q\n' "$wheelhouse"
for pair in "${selected_pairs[@]}"; do
    read -r runner_entry target_entry <<< "$pair"
    printf '  make runner/image/build RUNNER=%q TARGET=%q WHEELHOUSE=%q\n' \
        "${runner_entry#RUNNER=}" "${target_entry#TARGET=}" "$wheelhouse"
done
