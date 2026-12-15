#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
operation_begin "$root" test generation-oom
run=$operation_record_run
source "$operation_tools/test.sh"
test_capture test
read -r image < "$run/inputs/test-image.id"
operation_host_identity "$(dirname -- "$operation_tools")" "$image" python "$(id -u)" "$(id -g)"
common=(--pull never --init --network none --read-only --user "$operation_host_uid:$operation_host_gid"
    --cap-drop ALL --security-opt no-new-privileges:true --pids-limit 32 --cpus 1
    --tmpfs /tmp:size=8m,mode=1777,noexec,nosuid,nodev
    --mount "type=bind,src=$run/inputs/repository/tests/unit,dst=/test-suites/unit,readonly"
    --log-driver json-file --log-opt max-size=1m --log-opt max-file=1 --entrypoint python)
for stage in e01 e02; do
    mkdir -m 700 -- "$run/inputs/$stage-session"
    operation_create "${common[@]}" --memory 64m --memory-swap 64m --restart no \
        --mount "type=bind,src=$run/inputs/$stage-session,dst=/run/oom-proof" \
        "$image" -B -P /test-suites/unit/oom_recovery.py supervise "$stage"
    runner=$operation_container
    operation_create "${common[@]}" --memory 128m --memory-swap 128m \
        --mount "type=bind,src=$run/inputs/$stage-session,dst=/run/oom-proof" \
        "$image" -B -P /test-suites/unit/oom_recovery.py client "$stage"
    client=$operation_container
    ordered_container_retirement=true
    operation_retire_order+=("$client" "$runner")
    operation_call 'start OOM witnesses' 30 stdio "${engine[@]}" start "$runner" "$client"
    operation_call 'join OOM client' 75 stdio "${engine[@]}" wait "$client" > "$run/logs/$stage.client-status"
    [[ $(cat "$run/logs/$stage.client-status") == 0 ]]
    operation_metadata "$run/inputs/$stage.runner-state" inspect --format '{{.State.Running}} {{.RestartCount}}' "$runner"
    [[ $(cat "$run/inputs/$stage.runner-state") == 'true 0' ]]
    operation_call 'stop OOM supervisor' 30 stdio "${engine[@]}" stop --time 25 "$runner"
    operation_call 'join OOM supervisor' 30 stdio "${engine[@]}" wait "$runner" > "$run/logs/$stage.runner-status"
    [[ $(cat "$run/logs/$stage.runner-status") == 0 ]]
    operation_call 'collect OOM client evidence' 30 stdio "${engine[@]}" logs --tail 40 "$client" > "$run/logs/$stage.client.log" 2>&1
    operation_call 'collect OOM supervisor evidence' 30 stdio "${engine[@]}" logs --tail 40 "$runner" > "$run/logs/$stage.runner.log" 2>&1
done
