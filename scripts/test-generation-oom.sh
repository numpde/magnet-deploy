#!/usr/bin/env bash
set -euo pipefail
source scripts/image-operation-lock.sh
hold_image_operation_lock "$(pwd -P)"

# Make selects the default local engine for both image preparation and this proof.
docker() { timeout 30s docker --context default "$@"; }

image=$(docker image inspect --format '{{.Id}}' magnet-deploy/python-unit-test:local)
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || { printf '%s\n' 'Cannot run OOM proof: Docker did not identify the installed test image.' >&2; exit 2; }
scratch=$(mktemp -d)
token=$(cat /proc/sys/kernel/random/uuid)
volume="magnet-oom-$token"
volume_created=0

cleanup() {
    local status=$? id
    trap - EXIT
    for participant in client runner; do
        if [[ -f "$scratch/$participant.cid" ]]; then
            id=$(cat "$scratch/$participant.cid")
            if [[ "$id" =~ ^[0-9a-f]{64}$ ]]; then
                docker rm --force "$id" >/dev/null || { printf '%s\n' "OOM proof cleanup could not remove container $id" >&2; status=1; }
            else
                printf '%s\n' 'OOM proof cleanup found a malformed container receipt.' >&2
                status=1
            fi
        fi
    done
    if (( volume_created )); then
        docker volume rm "$volume" >/dev/null || { printf '%s\n' "OOM proof cleanup could not remove volume $volume" >&2; status=1; }
    fi
    rm -rf -- "$scratch"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for stage in e01 e02; do
    docker volume create --label "io.magnet.oom-proof=$token" --driver local \
        --opt type=tmpfs --opt device=tmpfs --opt o=size=1m,uid=65532,gid=65532,mode=0700 "$volume" >/dev/null
    volume_created=1
    common=(--pull never --init --network none --read-only --user 65532:65532
        --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 32 --cpus 1
        --tmpfs /tmp:size=8m,mode=1777,noexec,nosuid,nodev
        --label "io.magnet.oom-proof=$token" --mount "type=volume,src=$volume,dst=/run/oom-proof"
        --log-driver json-file --log-opt max-size=1m --log-opt max-file=1 --entrypoint python)
    docker create "${common[@]}" --memory 64m --memory-swap 64m --restart no \
        --cidfile "$scratch/runner.cid" "$image" -B -P /test-suites/unit/oom_recovery.py supervise "$stage" >/dev/null
    runner=$(cat "$scratch/runner.cid")
    docker create "${common[@]}" --memory 128m --memory-swap 128m \
        --cidfile "$scratch/client.cid" "$image" -B -P /test-suites/unit/oom_recovery.py client "$stage" >/dev/null
    client=$(cat "$scratch/client.cid")
    docker start "$runner" "$client" >/dev/null
    status=$(timeout 75s docker --context default wait "$client")
    docker logs --tail 40 "$client"
    [[ "$status" == 0 ]] || { docker logs --tail 40 "$runner"; printf '%s\n' "$stage OOM recovery client failed (exit $status)." >&2; exit 1; }
    supervisor_state=$(docker inspect --format '{{.State.Running}} {{.RestartCount}}' "$runner")
    [[ "$supervisor_state" == 'true 0' ]] || { printf '%s\n' "$stage OOM proof did not retain the original running SDK supervisor without a container restart." >&2; exit 1; }
    docker stop --time 25 "$runner" >/dev/null
    runner_status=$(docker wait "$runner")
    [[ "$runner_status" == 0 ]] || { printf '%s\n' "$stage OOM proof supervisor did not exit cleanly after confirmed child retirement (exit $runner_status)." >&2; exit 1; }
    printf '%s\n' "$stage: original SDK supervisor survived child OOM; both children retired and supervisor stopped."
    docker rm --force "$client" "$runner" >/dev/null
    rm -- "$scratch/client.cid" "$scratch/runner.cid"
    docker volume rm "$volume" >/dev/null
    volume_created=0
done
