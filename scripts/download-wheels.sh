#!/usr/bin/env bash
set -euo pipefail

source scripts/operator-input.sh
runner_selection='' target_selection='' wheelhouse='' interface=''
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
resolve_network_interface interface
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
mkdir -p -- "$wheelhouse"
inputs='' stage=''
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
        printf 'Cannot confirm retirement of wheel download %s: %s. Input directory %q and stage %q were retained.\n' \
            "$container_name" "$retirement_error" "$inputs" "$stage" >&2
        (( status != 0 )) || status=1
    else
        for directory in "$inputs" "$stage"; do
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
    stage=$(mktemp -d "$wheelhouse/.magnet-download.XXXXXXXX")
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
        python_declaration="$inputs/Dockerfile.lock"
    fi
    printf 'Preparing %s.\n' "$label"
    if [[ "$mode" == native ]]; then
        cp provider-core-native-install.lock "$inputs/"
    else
        cp provider-core-install.lock "$inputs/"
    fi
    cp provider-core-release.json "$inputs/"
    cp scripts/download-wheels.py "$inputs/"
    cp scripts/wheelhouse-proxy.py "$inputs/"
    image=$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$python_declaration")
    [[ "$image" =~ ^docker.io/library/python:[a-zA-Z0-9.-]+@sha256:[0-9a-f]{64}$ ]] || {
        printf '%s\n' 'Cannot download packages: the selected Dockerfile must name one Python base image by SHA-256 digest.' >&2
        exit 2
    }
    cache="$wheelhouse/.pip-cache"
    [[ ! -L "$cache" ]] || { printf '%s\n' 'Cannot download wheels: the selected pool has a symlink at .pip-cache.' >&2; exit 2; }
    mkdir -p -- "$cache"
    create_attempted=1
    network_arguments=(--network bridge)
    if [[ "$interface" != system ]]; then
        resolver=/run/systemd/resolve/resolv.conf
        [[ -r "$resolver" ]] || resolver=/etc/resolv.conf
        network_arguments=(--network host --mount "type=bind,src=$resolver,dst=/run/systemd/resolve/resolv.conf,readonly")
    fi
    container=$(docker create --pull never --platform linux/amd64 "${network_arguments[@]}" \
        --name "$container_name" --init \
        --label "io.magnet.wheel-download=$token" \
        --env HTTP_PROXY= --env HTTPS_PROXY= --env FTP_PROXY= --env ALL_PROXY= --env NO_PROXY= \
        --env http_proxy= --env https_proxy= --env ftp_proxy= --env all_proxy= --env no_proxy= \
        --env TMPDIR=/stage/.tmp \
        --read-only --user "$(id -u):$(id -g)" --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 64 --cpus 2 \
        --memory 2g --memory-swap 2g --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m \
        --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 \
        --mount "type=bind,src=$inputs,dst=/input,readonly" \
        --mount "type=bind,src=$wheelhouse,dst=/pool,readonly" \
        --mount "type=bind,src=$cache,dst=/cache" \
        --mount "type=bind,src=$stage,dst=/stage" \
        "$image" python -I /input/download-wheels.py "$interface" "$mode")
    [[ "$container" =~ ^[0-9a-f]{64}$ ]] || {
        printf '%s\n' 'Cannot identify the wheel download container; no package publication was attempted.' >&2
        container=''
        exit 2
    }
    client_status=0
    setsid timeout --signal=TERM --kill-after=5s 6h docker --host "$DOCKER_HOST" start --attach "$container" &
    client_pid=$!
    wait "$client_pid" || client_status=$?
    if kill -0 -- "-$client_pid" 2>/dev/null; then
        printf 'Cannot complete %s: the attached Docker client exited while local client processes remain. Staged packages were not added; earlier pool additions remain.\n' "$label" >&2
        exit 1
    fi
    client_pid=''
    if (( client_status != 0 )); then
        printf 'Cannot complete %s: the attached Docker client exited with status %s. Its staged packages were not added; earlier pool additions remain.\n' "$label" "$client_status" >&2
        exit "$client_status"
    fi
    status=$(docker wait "$container")
    docker rm --force "$container" >/dev/null
    container=''
    create_attempted=0
    [[ "$status" == 0 ]] || { printf '%s\n' 'Wheel download failed; existing pool files and the pip cache are preserved.' >&2; exit 1; }

    # Same-filesystem hard links publish additively without replacing a cache entry.
    shopt -s nullglob
    for file in "$stage/"*.whl "$stage/"*.tar.gz; do
        [[ ! -L "$file" ]] || continue
        [[ -f "$file" ]] || { printf '%s\n' 'Cannot publish downloaded wheels: the private stage contains a non-regular package file.' >&2; exit 1; }
        destination="$wheelhouse/${file##*/}"
        if ! publication_error=$(ln -T -- "$file" "$destination" 2>&1); then
            [[ -f "$destination" && ! -L "$destination" ]] && cmp -s -- "$file" "$destination" || {
                if [[ -e "$destination" || -L "$destination" ]]; then
                    printf 'Cannot publish package %q: the existing pool entry could not be confirmed to contain identical bytes.\n' "${file##*/}" >&2
                else
                    printf 'Cannot publish package %q: hard-link creation failed.\n' "${file##*/}" >&2
                fi
                printf '%s\n' "$publication_error" 'Existing pool entries and any earlier additions were preserved.' >&2
                exit 1
            }
        fi
    done
    rm -rf -- "$inputs" "$stage"
    inputs='' stage=''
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
