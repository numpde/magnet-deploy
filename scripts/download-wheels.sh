#!/usr/bin/env bash
set -euo pipefail

source scripts/operator-input.sh
runner_selection='' target_selection='' wheelhouse='' interface=''
inventory=$(bash scripts/list-runner-targets.sh)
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
source scripts/image-operation-lock.sh
hold_image_operation_lock "$repo_root"
[[ "$wheelhouse" != / ]] || { printf '%s\n' 'Cannot use the filesystem root as WHEELHOUSE; select a cache directory to limit worker access.' >&2; exit 2; }
case "$repo_root/" in
    "$wheelhouse/"*) printf '%s\n' 'Cannot use the repository root or its ancestors as WHEELHOUSE; select a cache subdirectory to limit the files exposed to the download worker.' >&2; exit 2 ;;
esac
case "$wheelhouse" in
    *','*|*$'\n'*|*$'\r'*) printf '%s\n' 'Cannot mount WHEELHOUSE: this download lane requires a path without commas or line breaks.' >&2; exit 2 ;;
esac

python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir make/bootstrap/acquisition
owner="$repo_root/make/bootstrap/acquisition/acquisition_tool/owner.sh"
[[ -f "$owner" && ! -L "$owner" ]] || {
    printf '%s\n' 'Cannot prepare WHEELHOUSE: the verified shared acquisition owner is missing; refresh the SDK bootstrap.' >&2
    exit 2
}
source "$owner"

bootstrap_image=$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' containers/provider/Dockerfile)
[[ "$bootstrap_image" =~ ^docker.io/library/python:[a-zA-Z0-9.-]+@sha256:[0-9a-f]{64}$ ]] || {
    printf '%s\n' 'Cannot prepare WHEELHOUSE: the provider Dockerfile must name one Python base image by SHA-256 digest.' >&2
    exit 2
}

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
revision=$(git -C "$repo_root" rev-parse HEAD)
run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation acquire --profile wheels \
    --engine "$MAGNET_DOCKER_ENDPOINT" --revision "$revision" --wheelhouse "$wheelhouse" --output wheelhouse.json)
printf 'Wheel acquisition record: %s\n' "$run" >&2
work="$run/inputs"
umask 077
completed=0
receipt="$work/retired"
cleanup_inputs() {
    local status=$?
    trap - EXIT
    if (( completed )); then exit "$status"; fi
    if [[ ! -e "$work/installer-build.pending" ]] && [[ -f "$receipt" && ! -L "$receipt" ]] && cmp -s "$receipt" <(printf 'retired\n'); then
        if (( status != 0 )); then
            if ! python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status"; then
                printf 'Could not publish the settled wheel acquisition failure; inspect %s.\n' "$run" >&2
            fi
        fi
    else
        if [[ -e "$work/installer-build.pending" ]]; then
            printf 'Installer image preparation did not complete; private inputs remain at %q.\n' "$work" >&2
        else
            printf 'Cannot confirm acquisition retirement; private inputs remain at %q.\n' "$work" >&2
        fi
        (( status != 0 )) || status=1
    fi
    exit "$status"
}
trap cleanup_inputs EXIT

acquire_selections() {
    local selection inputs mode label python_declaration image runner_entry target_entry runner target
    local phase acquired worker_exit status route_selected=0 ordinal=0 pool_mount installer_context installer_dockerfile installer_prefix
    local -a create_args app_args
    for selection in common "${selected_pairs[@]}"; do
        ordinal=$((ordinal + 1))
        inputs="$work/input-$ordinal"
        mkdir -m 700 -- "$inputs" || return $?
        mkdir -- "$inputs/dependencies" || return $?
        if [[ "$selection" == common ]]; then
            mode=common
            label='common provider/test dependencies'
            cp requirements.lock "$inputs/requirements.lock" || return $?
            cp containers/provider/Dockerfile "$inputs/Dockerfile" || return $?
            python_declaration="$inputs/Dockerfile"
        else
            mode=native
            read -r runner_entry target_entry <<< "$selection"
            runner=${runner_entry#RUNNER=}
            target=${target_entry#TARGET=}
            label="$runner on $target"
            cp "models/$runner/runner/targets/$target/requirements.lock" "$inputs/requirements.lock" || return $?
            cp "models/$runner/runner/targets/$target/Dockerfile.lock" "$inputs/Dockerfile.lock" || return $?
            cp "models/$runner/runner/build-requirements.lock" "$inputs/" || return $?
            cp containers/runner-lock/torch-sources.json "$inputs/" || return $?
            python_declaration="$inputs/Dockerfile.lock"
        fi
        printf 'Preparing %s.\n' "$label"
        cp pyproject.toml "$inputs/pyproject.toml" || return $?
        if [[ "$mode" == native ]]; then
            cp dependencies/provider-core-native.lock "$inputs/dependencies/" || return $?
        else
            cp dependencies/provider-core-api.lock "$inputs/dependencies/" || return $?
        fi
        cp dependencies/provider-core-release.json "$inputs/dependencies/" || return $?
        cp scripts/acquire-wheelhouse-tool.py scripts/provider-wheel-report.py wheelhouse-tool-release.json "$inputs/" || return $?
        cp scripts/stage-wheels.py scripts/download-wheels.py "$inputs/" || return $?
        image=$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$python_declaration") || return $?
        [[ "$image" =~ ^docker.io/library/python:[a-zA-Z0-9.-]+@sha256:[0-9a-f]{64}$ ]] || {
            printf '%s\n' 'Cannot download packages: the selected Dockerfile must name one Python base image by SHA-256 digest.' >&2
            return 2
        }
        installer_context="$inputs/installer-context"
        installer_dockerfile=containers/provider/Dockerfile
        installer_prefix=source/
        if [[ "$mode" == native ]]; then
            installer_dockerfile="models/$runner/runner/Dockerfile.runner"
            installer_prefix=''
        fi
        mkdir -p "$installer_context/${installer_prefix}${installer_dockerfile%/*}" \
            "$installer_context/${installer_prefix}make/bootstrap/acquisition/acquisition_tool"
        cp "$installer_dockerfile" "$installer_context/$installer_prefix$installer_dockerfile"
        cp -a make/bootstrap/acquisition/acquisition_tool/installer \
            "$installer_context/${installer_prefix}make/bootstrap/acquisition/acquisition_tool/"
        cp -a make/bootstrap/acquisition/type_requirements.py "$installer_context/${installer_prefix}make/bootstrap/acquisition/"
        if [[ $(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' \
            "$installer_context/$installer_prefix$installer_dockerfile") != "$image" ]]; then
            printf '%s\n' 'Cannot prepare the installer: the consuming image and selected target declare different Python bases.' >&2
            return 2
        fi
        : > "$work/installer-build.pending" || return $?
        prepare_installer_image "$installer_context" "$installer_prefix$installer_dockerfile" \
            "${installer_prefix}make/bootstrap/acquisition/acquisition_tool/installer" "$work/installer-image-id-$ordinal" linux/amd64 \
            > "$run/logs/installer-$ordinal.log" 2>&1 || {
                status=$?
                if (( status < 124 )); then rm -- "$work/installer-build.pending" || return $?; fi
                cat "$run/logs/installer-$ordinal.log" >&2
                return "$status"
            }
        rm -- "$work/installer-build.pending" || return $?
        image=$installer_image
        phase=check
        acquired=0
        while :; do
            pool_mount="type=bind,src=$wheelhouse,dst=/pool,readonly"
            if [[ "$phase" == acquire ]]; then
                if (( ! route_selected )); then
                    resolve_network_interface interface || return $?
                    acquisition_set_route "$interface" || return $?
                    route_selected=1
                fi
                pool_mount="type=bind,src=$wheelhouse,dst=/pool"
            fi
            create_args=(--platform linux/amd64 --init --read-only --cap-drop ALL
                --security-opt no-new-privileges:true --pids-limit 64 --cpus 2
                --memory 2g --memory-swap 2g --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m
                --log-driver json-file --log-opt max-size=10m --log-opt max-file=3
                --env TMPDIR=/tmp --env FTP_PROXY= --env ftp_proxy=
                --mount "type=bind,src=$inputs,dst=/input,readonly" --mount "$pool_mount")
            app_args=(python -I -B /input/download-wheels.py "$interface" "$mode" "$phase")
            worker_exit=''
            if [[ "$phase" == check ]]; then
                acquisition_worker --timeout 21600 offline worker_exit "$image" create_args app_args \
                    > "$run/logs/worker-$ordinal-$phase-$acquired.log" 2>&1 || { status=$?; cat "$run/logs/worker-$ordinal-$phase-$acquired.log" >&2; return "$status"; }
            else
                acquisition_worker --timeout 21600 online worker_exit "$image" create_args app_args \
                    > "$run/logs/worker-$ordinal-$phase-$acquired.log" 2>&1 || { status=$?; cat "$run/logs/worker-$ordinal-$phase-$acquired.log" >&2; return "$status"; }
            fi
            if [[ "$phase" == check && "$worker_exit" == 3 ]]; then
                (( acquired == 0 )) || {
                    printf 'Cannot complete %s: locked packages are still missing after acquisition; no further download was started.\n' "$label" >&2
                    return 1
                }
                phase=acquire
                continue
            fi
            [[ "$worker_exit" == 0 ]] || {
                cat "$run/logs/worker-$ordinal-$phase-$acquired.log" >&2
                printf 'Cannot complete %s: the wheel worker exited with status %s; check the preceding diagnostic.\n' "$label" "$worker_exit" >&2
                return "$worker_exit"
            }
            if [[ "$phase" == acquire ]]; then
                acquired=1
                phase=check
                continue
            fi
            break
        done
        printf 'Packages for %s are available in WHEELHOUSE.\n' "$label"
    done
}

acquisition_scope --endpoint "$DOCKER_HOST" --bootstrap-image "$bootstrap_image" --retired-receipt "$receipt" -- acquire_selections
[[ -f "$receipt" && ! -L "$receipt" ]] && cmp -s "$receipt" <(printf 'retired\n') || {
    printf '%s\n' 'Cannot confirm acquisition retirement: the shared owner did not provide its completed receipt.' >&2
    exit 2
}
python3 -B - "$repo_root" "$run" "$wheelhouse" <<'PYRECEIPT'
import hashlib, pathlib, sys
sys.path.insert(0, sys.argv[1])
from make.bootstrap.acquisition.tools.work import write_record
run = pathlib.Path(sys.argv[2])
locks = [{"input": path.relative_to(run).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
         for path in sorted((run / "inputs").glob("input-*/requirements.lock"))]
write_record(run / 'wheelhouse.json', {'wheelhouse': sys.argv[3], 'verified_locks': locks})
PYRECEIPT
python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" complete "$run"
completed=1
printf '%s\n' 'Common dependencies and all selected runner/target pairs are prepared. Image builds select and verify their inputs offline.'
printf '%s\n' 'Next commands:'
printf '  make test-image/base/build WHEELHOUSE=%q\n' "$wheelhouse"
printf '  make build PROFILE=<selected profile> WHEELHOUSE=%q DOCKER_CONTEXT=<local-context>\n' "$wheelhouse"
