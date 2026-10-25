#!/usr/bin/env bash
# Explicit opt-in API mutations; the second contained phase only parses receipts.
set -euo pipefail
umask 077
repository_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "$repository_root/scripts/operator-input.sh"
unset DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH DOCKER_CONTEXT
engine=(docker --context default)
docker_call() { timeout --signal=TERM --kill-after=5s 30s "${engine[@]}" "$@"; }
for name in API_ORIGIN PROJECT_REF PROVIDER_REF CLIENT_CREDENTIAL OUTPUT API_CLIENT_IMAGE G01_RUNNER_IMAGE; do
    origin_name=${name}_INPUT_ORIGIN
    value_name=${name}_INPUT
    [[ ${!origin_name-undefined} == 'command line' && -n ${!value_name-} ]] || {
        printf 'Cannot run G01 API regression: supply %s explicitly on the Make command line. No Job was created.\n' "$name" >&2
        exit 2
    }
done
for image in "$API_CLIENT_IMAGE_INPUT" "$G01_RUNNER_IMAGE_INPUT"; do
    [[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || { printf '%s\n' 'Select immutable local API client and G01 runner image IDs; no image is pulled.' >&2; exit 2; }
done
for name in CLIENT_CREDENTIAL_INPUT OUTPUT_INPUT; do
    path=${!name}
    [[ $path != *','* && $path != *$'\n'* && $path != *$'\r'* && ! -L $path ]] || {
        printf '%s must name a path without a final symlink, comma or line break.\n' "${name%_INPUT}" >&2; exit 2;
    }
    printf -v "$name" '%s' "$(realpath -m -- "$path")"
done
[[ -f $CLIENT_CREDENTIAL_INPUT && $(stat -c '%u:%a' "$CLIENT_CREDENTIAL_INPUT") =~ ^$(id -u):(400|600)$ ]] || {
    printf '%s\n' 'Client credential must be a caller-owned mode 0400 or 0600 regular file.' >&2; exit 2;
}
[[ ! -e $OUTPUT_INPUT && ! -L $OUTPUT_INPUT ]] || {
    printf '%s\n' 'Use a fresh OUTPUT directory. Preserve existing operation identities; this target never resubmits a Job.' >&2; exit 2;
}
mkdir -m 700 -- "$OUTPUT_INPUT"
scratch=$(mktemp -d)
token=$(cat /proc/sys/kernel/random/uuid)
cleanup() {
    local status=$? phase identifier cleanup_status=0
    trap - EXIT
    for phase in signer-check parser-check api verify; do
        [[ -f $scratch/$phase.cid ]] || continue
        identifier=$(cat "$scratch/$phase.cid")
        if [[ $identifier =~ ^[0-9a-f]{64}$ ]] && cmp -s "$scratch/$phase.created" <(printf '%s\n' "$identifier"); then
            docker_call rm --force "$identifier" >/dev/null || cleanup_status=$?
        else
            printf 'Cannot confirm API witness helper ownership for %s; retain %s and the original operation identities.\n' "$phase" "$scratch" >&2
            cleanup_status=2
        fi
    done
    if (( cleanup_status == 0 )); then rm -rf -- "$scratch"; else
        printf 'API witness helper cleanup is unconfirmed; retain %s and %s. Do not resubmit its Jobs.\n' "$scratch" "$OUTPUT_INPUT" >&2
    fi
    (( status != 0 || cleanup_status == 0 )) || status=$cleanup_status
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
worker=(--pull never --init --read-only --user "$(id -u):$(id -g)" --cap-drop ALL
    --security-opt no-new-privileges:true --cpus 1 --memory 512m --memory-swap 512m --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m
    --log-driver json-file --log-opt max-size=10m --log-opt max-file=3
    --mount "type=bind,src=$repository_root/tests/model_behavior,dst=/test-suites/model_behavior,readonly"
    --mount "type=bind,src=$OUTPUT_INPUT,dst=/output")
run_phase() {
    local phase=$1 budget=$2 identifier status
    shift 2
    docker_call create --name "magnet-g01-api-$token-$phase" --cidfile "$scratch/$phase.cid" \
        "${worker[@]}" "$@" > "$scratch/$phase.created"
    identifier=$(cat "$scratch/$phase.cid")
    [[ $identifier =~ ^[0-9a-f]{64}$ ]] && cmp -s "$scratch/$phase.created" <(printf '%s\n' "$identifier") || return 2
    docker_call start "$identifier" >/dev/null
    status=$(timeout --signal=TERM --kill-after=5s "${budget}s" "${engine[@]}" wait "$identifier") || return $?
    docker_call logs --tail 100 "$identifier"
    [[ $status == 0 ]] || { printf 'G01 API witness phase %s failed with exit %s; preserve its original receipts.\n' "$phase" "$status" >&2; return 2; }
    docker_call rm --force "$identifier" >/dev/null
    rm -- "$scratch/$phase.cid" "$scratch/$phase.created"
}
# Both images are already installed. Import checks have no network/credentials
# and fail before any Job mutation if a selected runtime lacks its parser/signer.
run_phase signer-check 30 --network none --entrypoint python "$API_CLIENT_IMAGE_INPUT" -P -B -c 'from nmr_api.discovery_examples.sign_request import main'
run_phase parser-check 30 --network none --entrypoint python "$G01_RUNNER_IMAGE_INPUT" -P -B -c 'from rdkit import Chem'
run_phase api 2250 --network host \
    --mount "type=bind,src=$CLIENT_CREDENTIAL_INPUT,dst=/credential/signing.private.json,readonly" \
    --entrypoint python "$API_CLIENT_IMAGE_INPUT" -P -B /test-suites/model_behavior/run_g01_public_api.py \
    --origin "$API_ORIGIN_INPUT" --project "$PROJECT_REF_INPUT" --provider "$PROVIDER_REF_INPUT" \
    --credential /credential/signing.private.json --output /output
# This phase has no network or credential grant and never starts the native model.
run_phase verify 30 --network none --entrypoint python "$G01_RUNNER_IMAGE_INPUT" \
    -P -B /test-suites/model_behavior/run_g01_public_api.py --verify-structures --output /output
