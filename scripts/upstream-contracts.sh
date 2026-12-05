#!/usr/bin/env bash
# Capture the pinned API source through the common materializer, then execute
# the real signing/projection checks in the selected immutable test environment.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
action=$1
case $action in check|write|diff) ;; *) exit 2 ;; esac
[[ ${NMR_API_V1_DIR_INPUT_ORIGIN-} == 'command line' && -n ${NMR_API_V1_DIR_INPUT-} ]] || {
    printf '%s\n' 'Supply NMR_API_V1_DIR=<upstream checkout> explicitly.' >&2; exit 2;
}
export PYTHONPATH=$root
source "$root/make/bootstrap/acquisition/tools/container_operation.sh"
lease=()
if [[ $action == write ]]; then lease=(--exclusive); fi
operation_begin "${lease[@]}" "$root" test "upstream-$action" projection.json
run=$operation_record_run
source "$operation_tools/test.sh"
test_capture test
read -r image < "$run/inputs/test-image.id"
revision=$(python3 -B -c 'import json,sys; from pathlib import Path; from make.bootstrap.acquisition.acquisition_tool.context import read_regular_file; print(json.loads(read_regular_file(Path(sys.argv[1]))[0])["source_revision"])' "$run/inputs/repository/contracts/upstream/nmr_api_v1/manifest.json")
if [[ $action == diff ]]; then
    [[ ${NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN-} == 'command line' && -n ${NMR_API_V1_CANDIDATE_REVISION_INPUT-} ]] || {
        printf '%s\n' 'Supply NMR_API_V1_CANDIDATE_REVISION=<full commit> explicitly for a candidate comparison.' >&2; exit 2;
    }
    revision=$NMR_API_V1_CANDIDATE_REVISION_INPUT
fi
source_paths=(nmr_api/provider/schemas nmr_api/provider/openapi/openapi.v1.json)
if [[ $action != diff ]]; then
    source_paths+=(nmr_api/datetimes.py nmr_api/request_ids.py nmr_api/request_errors.py nmr_api/problem_kinds.py
        nmr_api/problem_vocabulary.py nmr_api/security/_validation.py nmr_api/security/credential_refs.py
        nmr_api/security/principal_refs.py nmr_api/security/authentication/_rfc9421_profile.py
        nmr_api/security/authentication/_rfc9421_target.py nmr_api/security/authentication/_rfc9421_types.py
        nmr_api/security/authentication/errors.py)
fi
operation_call --controller 'capture selected API contract' untimed stdio \
    bash -c 'trap "" HUP INT TERM; exec "$@"' bash python3 -B -c '
from pathlib import Path
import sys
from make.bootstrap.acquisition.acquisition_tool.context import materialize_git
materialize_git(repository_root=Path(sys.argv[1]), source_revision=sys.argv[2], capture_directory=Path(sys.argv[3]), source_selectors=sys.argv[4:])
' "$NMR_API_V1_DIR_INPUT" "$revision" "$run/inputs/upstream" "${source_paths[@]}"
mkdir -m 700 -- "$run/outputs"
operation_host_identity "$(dirname -- "$operation_tools")" "$image" python "$(id -u)" "$(id -g)"
worker=(--pull never --network none --read-only --user "$operation_host_uid:$operation_host_gid"
    --cap-drop ALL --security-opt no-new-privileges:true --cpus 1 --memory 512m --pids-limit 64
    --tmpfs /tmp:size=32m,mode=1777,noexec,nosuid,nodev
    --mount "type=bind,src=$run/inputs/upstream,dst=/upstream,readonly"
    --mount "type=bind,src=$run/inputs/repository/repository_checks,dst=/checks,readonly"
    --mount "type=bind,src=$run/inputs/repository/contracts/upstream/nmr_api_v1,dst=/base,readonly"
    --mount "type=bind,src=$run/outputs,dst=/rendered"
    --entrypoint python)
if [[ $action != diff ]]; then
    operation_run 60 "${worker[@]}" "$image" -P /checks/verify_upstream_http_signing.py --source /upstream
fi
operation_run 60 "${worker[@]}" "$image" -P /checks/render_upstream_projection.py \
    --source /upstream --output-parent /rendered --source-revision "$revision"
manifest_digest=$(sha256sum "$run/outputs/nmr_api_v1/manifest.json")
case $action in
    check) operation_call 'compare reviewed API contract' 30 stdio diff -ru "$root/contracts/upstream/nmr_api_v1" "$run/outputs/nmr_api_v1" ;;
    diff) operation_run 60 "${worker[@]}" "$image" -P /checks/report_upstream_projection_delta.py --base /base --candidate /rendered/nmr_api_v1 ;;
    write)
        operation_call 'admit unchanged contract publication' 30 stdio diff -ru \
            "$run/inputs/repository/contracts/upstream/nmr_api_v1" "$root/contracts/upstream/nmr_api_v1"
        operation_call --controller --effect 'publish reviewed API contract' untimed stdio \
            bash -eu -c '
                mv --no-copy "$1" "$3"
                if mv --no-copy "$2" "$1"; then :; else status=$?; mv --no-copy "$3" "$1"; exit "$status"; fi
            ' bash "$root/contracts/upstream/nmr_api_v1" "$run/outputs/nmr_api_v1" "$run/inputs/previous-projection"
        operation_effect_pending=false
        ;;
esac
printf '{"source_revision":"%s","action":"%s","manifest_sha256":"%s"}\n' "$revision" "$action" "${manifest_digest%% *}" > "$run/projection.json"
