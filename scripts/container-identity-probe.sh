#!/usr/bin/env bash

# Resolve host-owned container bind access from one process on the selected
# engine. Callers retain their own operation labels and inventory verifier.
selected_engine_container_identity_map() (
    [[ $# -eq 16 ]] || return 2
    local image=$1 probe=$2 project=$3 service=$4 deployment=$5 operation=$6
    local checkout=$7 host_uid=$8 host_gid=$9 container_uid=${10} container_gid=${11}
    local map_reader=${12} purpose=${13} no_effect=${14}
    local recovery_instruction=${15} reconcile=${16}
    [[ -n "$no_effect" && -n "$recovery_instruction" ]] || return 2
    local token container_id receipt state pid pid_start_time identity_json identity_values status=0
    local create_dispatched=0 probe_retired=0 cleanup_status=0
    [[ "${DOCKER_HOST:-}" == unix:///* && \
        "${DOCKER_HOST:-}" == "${MAGNET_DOCKER_ENDPOINT:-}" ]] || {
        printf '%s\n' \
            "Cannot determine $purpose identities: this operation requires the local Unix socket selected by Make. $no_effect" >&2
        exit 2
    }
    if ! python3 -B -P "$map_reader" require-initial-namespaces; then
        printf 'Cannot determine %s identities: the host namespace check failed before the identity probe was created. %s\n' \
            "$purpose" "$no_effect" >&2
        exit 2
    fi
    token="$(python3 -B -P -c 'import secrets; print(secrets.token_hex(24))')" || return
    [[ "$token" =~ ^[0-9a-f]{48}$ ]] || {
        printf 'Cannot determine %s identities: the host could not create a valid probe token.\n' "$purpose" >&2
        exit 2
    }

    "$reconcile" "$deployment" "$project" "$probe" "$operation" "$purpose" || exit 2
    identity_probe_exit() {
        local original_status=$?
        trap - EXIT
        "$reconcile" "$deployment" "$project" "$probe" "$operation" "$purpose" || cleanup_status=$?
        if (( cleanup_status != 0 )); then
            printf 'Cannot determine %s identities: probe cleanup could not be confirmed. %s\n' "$purpose" "$no_effect" >&2
            exit 2
        fi
        if (( create_dispatched != 0 )); then
            printf 'Cannot confirm %s identities: creation of probe %s may still be pending after the client stopped. %s %s\n' \
                "$purpose" "$probe" "$no_effect" "$recovery_instruction" >&2
            exit 2
        fi
        if [[ -n "$container_id" && -z "$pid_start_time" ]]; then
            printf 'Cannot confirm %s identities: process retirement for probe %s was not established. %s %s\n' \
                "$purpose" "$probe" "$no_effect" "$recovery_instruction" >&2
            exit 2
        fi
        if [[ -n "$pid_start_time" ]] && (( probe_retired == 0 )); then
            python3 -B -P "$map_reader" require-process-retired "$pid" "$pid_start_time" || {
                printf 'Cannot confirm %s identities: process %s from probe %s may still be running. %s %s\n' \
                    "$purpose" "$pid" "$probe" "$no_effect" "$recovery_instruction" >&2
                exit 2
            }
        fi
        exit "$original_status"
    }
    trap identity_probe_exit EXIT

    create_dispatched=1
    container_id="$(timeout --foreground --kill-after=30s 60s docker run --detach --pull never --name "$probe" \
        --label "com.docker.compose.project=$project" \
        --label "com.docker.compose.service=$service" \
        --label com.docker.compose.oneoff=True \
        --label "com.docker.compose.project.working_dir=$checkout" \
        --label "io.magnet.deployment=$deployment" \
        --label "io.magnet.operation=$operation" \
        --network none --read-only --user 0:0 --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 2 \
        --memory 32m --memory-swap 32m --cpus 0.1 \
        --entrypoint python3 "$image" -c 'import time; time.sleep(120)' "$token")" || status=$?
    (( status == 0 )) || {
        printf 'Cannot determine %s identities: the selected engine could not start the bounded identity probe. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    [[ "$container_id" =~ ^[0-9a-f]{64}$ ]] || {
        printf 'Cannot determine %s identities: the selected engine returned an invalid probe ID. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    create_dispatched=0

    status=0
    receipt="$(timeout --foreground --kill-after=30s 30s docker inspect --format '{{.Id}} {{.State.Status}} {{.State.Pid}}' "$container_id")" || status=$?
    (( status == 0 )) || {
        printf 'Cannot determine %s identities: the selected engine could not inspect the live probe. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    read -r observed_id state pid extra <<< "$receipt"
    [[ "$observed_id" == "$container_id" && "$state" == running && \
        "$pid" =~ ^[1-9][0-9]*$ && -z "${extra:-}" ]] || {
        printf 'Cannot determine %s identities: the engine did not identify one live probe process. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    pid_start_time="$(python3 -B -P "$map_reader" process-start-time "$pid")" || {
        printf 'Cannot determine %s identities: the live probe process identity could not be established. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    [[ "$pid_start_time" =~ ^[0-9]+$ ]] || {
        printf 'Cannot determine %s identities: the live probe process identity was malformed. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }

    identity_json="$(python3 -B -P "$map_reader" \
        "$pid" "$token" "$container_uid" "$container_gid" "$host_uid" "$host_gid")" || status=$?
    (( status == 0 )) || {
        printf 'Cannot determine %s identities: the live probe UID/GID maps do not cover the requested container and host identities exactly. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }

    status=0
    receipt="$(timeout --foreground --kill-after=30s 30s docker inspect --format '{{.Id}} {{.State.Status}} {{.State.Pid}}' "$container_id")" || status=$?
    (( status == 0 )) || {
        printf 'Cannot confirm %s identities: the selected engine could not recheck the live probe. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    read -r observed_id state pid_after extra <<< "$receipt"
    [[ "$observed_id" == "$container_id" && "$state" == running && \
        "$pid_after" == "$pid" && -z "${extra:-}" ]] || {
        printf 'Cannot confirm %s identities: the probe changed while its UID/GID maps were read. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    local pid_start_time_after
    pid_start_time_after="$(python3 -B -P "$map_reader" process-start-time "$pid")" || {
        printf 'Cannot confirm %s identities: the probe process changed while its UID/GID maps were read. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    [[ "$pid_start_time_after" == "$pid_start_time" ]] || {
        printf 'Cannot confirm %s identities: the probe process changed while its UID/GID maps were read. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }

    "$reconcile" "$deployment" "$project" "$probe" "$operation" "$purpose" || {
        printf 'Cannot confirm %s identities: probe container %s could not be reconciled after reading its UID/GID map. %s\n' \
            "$purpose" "$probe" "$no_effect" >&2
        exit 2
    }
    python3 -B -P "$map_reader" require-process-retired "$pid" "$pid_start_time" || {
        printf 'Cannot confirm %s identities: the selected engine removed the probe, but its host process did not retire. %s\n' "$purpose" "$no_effect" >&2
        exit 2
    }
    probe_retired=1
    trap - EXIT

    identity_values="$(python3 -B -P -c '
import json, sys
value = json.load(sys.stdin)
keys = ("operator_container_uid", "operator_container_gid", "provider_host_uid", "provider_host_gid")
print("\t".join(str(value[key]) for key in keys))
' <<< "$identity_json")" || return
    printf '%s\n' "$identity_values"
)

reconcile_wheelhouse_identity_probe() (
    [[ $# -eq 5 ]] || return 2
    local deployment=$1 project=$2 name=$3 operation=$4 purpose=$5
    local record status=0
    record="$(docker ps -a --no-trunc --filter "name=^/$name$" \
        --format '{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "io.magnet.operation"}}')" || status=$?
    (( status == 0 )) || {
        printf 'Cannot reconcile %s: Docker could not inspect reserved container %s. The requested operation was not started.\n' "$purpose" "$name" >&2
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
        printf 'Cannot reconcile %s: exact probe container %s could not be removed. The requested operation was not started.\n' "$purpose" "$name" >&2
        exit 2
    }
    local remaining
    remaining="$(docker ps -aq --no-trunc --filter "name=^/$name$")" || status=$?
    [[ "$status" == 0 && -z "$remaining" ]] || {
        printf 'Cannot reconcile %s: probe container %s remains or its removal could not be confirmed. The requested operation was not started.\n' "$purpose" "$name" >&2
        exit 2
    }
)
