#!/usr/bin/env bash
# Explicit opt-in API mutations; the second contained phase only parses receipts.
set -euo pipefail
umask 077
repository_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
source "${HUB_RELEASE_ROOT:?Run through make}/tools/container_operation.sh"
operation_begin "$repository_root" test g01-api
operation_call --controller "capture G01 witnesses" untimed stdio bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -I -S -B "$operation_tools/../hub/image_build.py" test-source "$repository_root" "$operation_record_run"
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
worker=(--pull never --init --read-only --cap-drop ALL
    --security-opt no-new-privileges:true --cpus 1 --memory 512m --memory-swap 512m --pids-limit 64
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m
    --log-driver json-file --log-opt max-size=10m --log-opt max-file=3
    --mount "type=bind,src=$operation_record_run/inputs/repository/tests/model_behavior,dst=/test-suites/model_behavior,readonly"
    --mount "type=bind,src=$OUTPUT_INPUT,dst=/output")
run_phase() {
    local phase=$1 budget=$2 selected_image
    shift 2
    case $phase in signer-check|api) selected_image=$API_CLIENT_IMAGE_INPUT ;; *) selected_image=$G01_RUNNER_IMAGE_INPUT ;; esac
    operation_host_identity "$(dirname -- "$operation_tools")" "$selected_image" python "$(id -u)" "$(id -g)"
    operation_run "$budget" "${worker[@]}" --user "$operation_host_uid:$operation_host_gid" "$@"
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
