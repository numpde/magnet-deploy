#!/usr/bin/env bash
set -euo pipefail

source_root=$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")
work=$(mktemp -d)
mkdir -m 0700 "$work/identity-state"
export FAKE_IDENTITY_STATE="$work/identity-state"
cleanup_work() {
    while IFS= read -r fake_pid; do
        [[ "$fake_pid" =~ ^[1-9][0-9]*$ ]] || continue
        kill "$fake_pid" 2>/dev/null || true
    done < <(find "$FAKE_IDENTITY_STATE" -name pid -type f -exec cat {} \;)
    rm -rf -- "$work"
}
trap cleanup_work EXIT
fixture="$work/repo"
mkdir -p "$fixture/scripts" "$fixture/containers/test" "$fixture/containers/provider" "$fixture/containers/runner-lock" "$work/bin"
cp "$source_root/Makefile" "$source_root/requirements.lock" \
    "$source_root/provider-core-install.lock" "$source_root/provider-core-native-install.lock" \
    "$source_root/provider-core-release.json" "$source_root/wheelhouse-tool-release.json" "$fixture/"
cp "$source_root/containers/test/Dockerfile.base" "$fixture/containers/test/"
cp "$source_root/containers/provider/Dockerfile" "$fixture/containers/provider/"
cp "$source_root/containers/runner-lock/torch-sources.json" "$fixture/containers/runner-lock/"
for name in operator-input.sh list-runner-targets.sh download-wheels.sh download-wheels.py acquire-wheelhouse-tool.py provider-wheel-report.py stage-wheels.py wheelhouse-proxy.py container-identity-probe.sh provider-container-id-map.py test-base-image.sh select-docker-endpoint.py; do
    cp "$source_root/scripts/$name" "$fixture/scripts/"
done

# The fake records declarations and models direct writes to the shared pool.
# It never runs Python, resolves packages or starts an Engine container.
cat > "$work/bin/docker" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
if [[ "$1 ${2:-}" == 'context ls' ]]; then
    printf '%s\t%s\n' selection-test unix:///tmp/magnet-wheelhouse-selection.sock
    exit 0
fi
if [[ "$1" == '--host' ]]; then
    [[ "$2" == "$DOCKER_HOST" ]]
    shift 2
else
    [[ "$DOCKER_HOST" == "$MAGNET_DOCKER_ENDPOINT" ]]
fi
action=$1
shift
case "$action" in
    run)
        probe_name= token= project= service= oneoff= checkout= deployment= operation=
        previous=
        for argument in "$@"; do
            [[ "$previous" != --name ]] || probe_name=$argument
            case "$argument" in
                com.docker.compose.project=*) project=${argument#*=} ;;
                com.docker.compose.service=*) service=${argument#*=} ;;
                com.docker.compose.oneoff=*) oneoff=${argument#*=} ;;
                com.docker.compose.project.working_dir=*) checkout=${argument#*=} ;;
                io.magnet.deployment=*) deployment=${argument#*=} ;;
                io.magnet.operation=*) operation=${argument#*=} ;;
            esac
            token=$argument
            previous=$argument
        done
        [[ "$probe_name" == *-input-identity && ${#token} == 48 ]] || exit 90
        probe_id=$(printf '%s' "$token" | sha256sum | cut -d ' ' -f 1)
        probe_dir="$FAKE_IDENTITY_STATE/$probe_id"
        mkdir -m 0700 "$probe_dir"
        python3 -c 'import time; time.sleep(120)' "$token" >/dev/null 2>&1 </dev/null &
        printf '%s\n' "$!" > "$probe_dir/pid"
        name=$probe_name
        for field in name project service oneoff checkout deployment operation; do
            printf '%s\n' "${!field}" > "$probe_dir/$field"
        done
        printf '%s\n' "$probe_id"
        ;;
    inspect)
        if [[ "${1:-}" == --format && "${2:-}" == '{{.Id}} {{.State.Status}} {{.State.Pid}}' ]]; then
            probe_dir="$FAKE_IDENTITY_STATE/${3:-}"
            [[ -d "$probe_dir" ]] || exit 1
            printf '%s running %s\n' "${3:-}" "$(cat "$probe_dir/pid")"
        else
            printf '%s\n' 'Unexpected identity-probe inspection.' >&2
            exit 2
        fi
        ;;
    ps)
        name= format= previous=
        for argument in "$@"; do
            if [[ "$previous" == --filter && "$argument" == name=^/*\$ ]]; then
                name=${argument#name=^/}; name=${name%\$}
            elif [[ "$previous" == --format ]]; then
                format=$argument
            fi
            previous=$argument
        done
        if [[ -n "$name" ]]; then
            for probe_dir in "$FAKE_IDENTITY_STATE"/*; do
                [[ -d "$probe_dir" && "$(cat "$probe_dir/name")" == "$name" ]] || continue
                if [[ "$*" == *'{{.Names}}'* ]]; then
                    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
                        "${probe_dir##*/}" "$(cat "$probe_dir/name")" \
                        "$(cat "$probe_dir/project")" "$(cat "$probe_dir/service")" \
                        "$(cat "$probe_dir/oneoff")" "$(cat "$probe_dir/checkout")" \
                        "$(cat "$probe_dir/deployment")" "$(cat "$probe_dir/operation")"
                elif [[ "${1:-}" == -aq ]]; then
                    printf '%s\n' "${probe_dir##*/}"
                fi
                exit 0
            done
        fi
        ;;
    create)
        worker_user= pool= previous=
        for argument in "$@"; do
            if [[ "$previous" == --user ]]; then worker_user=$argument; fi
            previous=$argument
            if [[ "$argument" == type=bind,src=*,dst=/input,readonly ]]; then
                inputs=${argument#type=bind,src=}
                inputs=${inputs%,dst=/input,readonly}
            fi
            if [[ "$argument" == type=bind,src=*,dst=/pool* ]]; then
                pool=${argument#type=bind,src=}
                pool=${pool%%,dst=/pool*}
            fi
        done
        [[ "$worker_user" == 0:0 ]] || { printf 'unexpected mapped wheel worker UID/GID: %s\n' "$worker_user" >&2; exit 89; }
        [[ -d "$pool" ]] || { printf '%s\n' 'shared wheelhouse was not mounted writable.' >&2; exit 88; }
        mode=${@: -2:1}
        phase=${!#}
        if [[ "$mode" == native ]]; then
            [[ -f "$inputs/provider-core-native-install.lock" && ! -e "$inputs/provider-core-install.lock" ]]
        else
            [[ -f "$inputs/provider-core-install.lock" && ! -e "$inputs/provider-core-native-install.lock" ]]
        fi
        printf '%s\n' "$pool" > "$FAKE_IDENTITY_STATE/wheel-pool"
        printf '%s\n' "$phase" > "$FAKE_IDENTITY_STATE/wheel-phase"
        if [[ ${CANCELLATION_WITNESS:-0} == 1 && "$phase" == acquire ]]; then
            printf '%s\n' "$inputs" > "$CANCELLATION_PATHS"
        fi
        if [[ "$phase" == check ]]; then
            [[ " $* " == *' --network none '* && " $* " == *'dst=/pool,readonly '* ]] || exit 87
            printf '%s %s\n' "$mode" "$(head -1 "$inputs/requirements.lock")" >> "$SELECTION_LOG"
        elif [[ ${FAKE_CHECK_MISSING:-0} == 1 ]]; then
            [[ " $* " == *' --network bridge '* ]] || exit 86
            printf 'acquire\n' >> "$FAKE_IDENTITY_STATE/network-used"
        fi
        printf '%064d\n' "$(wc -l < "$SELECTION_LOG")"
        ;;
    start)
        pool=$(<"$FAKE_IDENTITY_STATE/wheel-pool")
        if [[ "$(<"$FAKE_IDENTITY_STATE/wheel-phase")" == check ]]; then
            [[ ${CANCELLATION_WITNESS:-0} != 1 ]] || exit 3
            if [[ ${FAKE_CHECK_MISSING:-0} == 1 && ( ! -e "$FAKE_IDENTITY_STATE/acquired" || ${FAKE_CHECK_STILL_MISSING:-0} == 1 ) ]]; then exit 3; fi
            exit 0
        fi
        printf '%s\n' incomplete-wheel > "$pool/probe-1.0-py3-none-any.whl"
        if [[ ${CANCELLATION_WITNESS:-0} == 1 && "$(<"$FAKE_IDENTITY_STATE/wheel-phase")" == acquire ]]; then
            touch "$CANCELLATION_STARTED"
            if [[ ${CANCELLATION_ORPHAN:-0} == 1 ]]; then
                sleep 20 >/dev/null 2>&1 &
                exit 0
            fi
            if [[ ${CANCELLATION_RESIST:-0} == 1 ]]; then
                trap '' TERM
                sleep 20
                exit
            fi
            sleep 20 &
            child=$!
            trap 'kill "$child" 2>/dev/null || :; wait "$child" 2>/dev/null || :; exit 143' TERM
            wait "$child"
        fi
        printf '%s\n' complete-wheel-bytes > "$pool/probe-1.0-py3-none-any.whl"
        [[ ${FAKE_CHECK_MISSING:-0} != 1 ]] || touch "$FAKE_IDENTITY_STATE/acquired"
        ;;
    rm)
        probe_id=${1:-}
        [[ "$probe_id" != -f ]] || probe_id=${2:-}
        probe_dir="$FAKE_IDENTITY_STATE/$probe_id"
        if [[ -d "$probe_dir" ]]; then
            kill "$(cat "$probe_dir/pid")" 2>/dev/null || :
            rm -rf "$probe_dir"
            exit 0
        fi
        if [[ ${CANCELLATION_WITNESS:-0} == 1 && "$(<"$FAKE_IDENTITY_STATE/wheel-phase")" == acquire ]]; then
            touch "$CANCELLATION_REMOVED"
            [[ ${CANCELLATION_FAIL_REMOVE:-0} != 1 ]] || exit 1
        fi
        ;;
    logs) ;;
    wait)
        if [[ "$(<"$FAKE_IDENTITY_STATE/wheel-phase")" == check ]] && \
            { [[ ${CANCELLATION_WITNESS:-0} == 1 ]] || [[ ${FAKE_CHECK_MISSING:-0} == 1 && ( ! -e "$FAKE_IDENTITY_STATE/acquired" || ${FAKE_CHECK_STILL_MISSING:-0} == 1 ) ]]; }; then
            printf '3\n'
        else
            printf '0\n'
        fi
        ;;
    *) printf 'Unexpected Docker action in selection witness: %s\n' "$action" >&2; exit 2 ;;
esac
SH
chmod 0755 "$work/bin/docker"
cat > "$work/bin/python3" <<'PY'
#!/usr/bin/python3
import json
import os
import sys

arguments = sys.argv[1:]
helper_index = next((i for i, value in enumerate(arguments)
                     if value.endswith("/provider-container-id-map.py")), None)
if helper_index is not None:
    helper_arguments = arguments[helper_index + 1:]
    operation = helper_arguments[0] if helper_arguments else ""
    if operation == "require-initial-namespaces":
        status = int(os.environ.get("FAKE_INITIAL_NAMESPACE_STATUS", "0"))
        if status:
            print("Cannot verify the selected-engine map reader's host namespaces: test refusal.", file=sys.stderr)
        raise SystemExit(status)
    if operation == "process-start-time":
        print("12345")
        raise SystemExit(0)
    if operation == "require-process-retired":
        raise SystemExit(0)
    if len(helper_arguments) == 6 and operation.isdecimal():
        print(json.dumps({
            "operator_container_uid": 0,
            "operator_container_gid": 0,
            "provider_host_uid": 1000,
            "provider_host_gid": 1000,
        }))
        raise SystemExit(0)

os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
PY
chmod 0755 "$work/bin/python3"
export PATH="$work/bin:$PATH" SELECTION_LOG="$work/selection.log"
export SHELL=/bin/bash
export DOCKER_HOST=unix:///tmp/magnet-wheelhouse-selection.sock
export MAGNET_DOCKER_ENDPOINT="$DOCKER_HOST"
: > "$SELECTION_LOG"

declare_pair() {
    local runner=$1 target=$2 directory="$fixture/models/$1/runner"
    mkdir -p "$directory/targets/$target"
    printf '[project]\nname = "%s"\n' "$runner" > "$directory/pyproject.toml"
    cp "$source_root/models/e_01_jvae_nmrexp/runner/build-requirements.lock" "$directory/"
    cp "$source_root/models/e_01_jvae_nmrexp/runner/targets/cpu-x86_64/Dockerfile.lock" \
        "$source_root/models/e_01_jvae_nmrexp/runner/targets/cpu-x86_64/Dockerfile.lock.dockerignore" \
        "$directory/targets/$target/"
    printf '# selection: %s/%s\n' "$runner" "$target" > "$directory/targets/$target/requirements.lock"
}

declare_pair first_runner cpu-x86_64
inventory_before=$(sha256sum "$fixture/scripts/list-runner-targets.sh")
[[ "$($fixture/scripts/list-runner-targets.sh)" == 'RUNNER=first_runner TARGET=cpu-x86_64' ]]
declare_pair newly_declared added-target
[[ "$(sha256sum "$fixture/scripts/list-runner-targets.sh")" == "$inventory_before" ]]

# Exercise the existing real TTY prompts: all runners, then all eligible targets.
printf -v command '%q ' make --no-print-directory -C "$fixture" packages/wheelhouse \
    WHEELHOUSE=cache DOCKER_CONTEXT=selection-test
printf '1\n1\n' | timeout 20s script --quiet --return --command "$command" /dev/null > "$work/menu.log"
grep -Fq 'Select RUNNER:' "$work/menu.log"
grep -Fq 'newly_declared' "$work/menu.log"
grep -Fq 'Select TARGET:' "$work/menu.log"
grep -Fq 'added-target' "$work/menu.log"
! grep -Fq 'Select NETWORK_INTERFACE:' "$work/menu.log"
[[ $(wc -l < "$SELECTION_LOG") == 3 ]]
grep -q '^common ' "$SELECTION_LOG"
grep -Fxq 'native # selection: first_runner/cpu-x86_64' "$SELECTION_LOG"
grep -Fxq 'native # selection: newly_declared/added-target' "$SELECTION_LOG"
[[ ! -e "$fixture/cache/probe-1.0-py3-none-any.whl" ]]

: > "$SELECTION_LOG"
FAKE_CHECK_MISSING=1 make --no-print-directory -C "$fixture" packages/wheelhouse \
    RUNNER=first_runner TARGET=cpu-x86_64 WHEELHOUSE=cache NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test > "$work/missing.log" 2>&1
[[ -e "$FAKE_IDENTITY_STATE/network-used" && -e "$FAKE_IDENTITY_STATE/acquired" && \
   "$(grep -c '^common ' "$SELECTION_LOG")" == 2 ]] || {
    printf '%s\n' 'A missing input did not trigger one acquisition and an offline recheck.' >&2
    exit 2
}
rm -f "$fixture/cache/probe-1.0-py3-none-any.whl"
rm -f "$FAKE_IDENTITY_STATE/acquired" "$FAKE_IDENTITY_STATE/network-used"
: > "$SELECTION_LOG"
if FAKE_CHECK_MISSING=1 FAKE_CHECK_STILL_MISSING=1 make --no-print-directory -C "$fixture" packages/wheelhouse \
    RUNNER=first_runner TARGET=cpu-x86_64 WHEELHOUSE=cache NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test > "$work/still-missing.log" 2>&1; then
    printf '%s\n' 'An incomplete pool was accepted after acquisition.' >&2
    exit 2
fi
[[ "$(wc -l < "$FAKE_IDENTITY_STATE/network-used")" == 1 ]] && \
    grep -Fq 'still missing after acquisition' "$work/still-missing.log"
rm -f "$fixture/cache/probe-1.0-py3-none-any.whl"

: > "$SELECTION_LOG"
printf '%s\n' 'preserved existing bytes' > "$fixture/cache/existing-1.0-py3-none-any.whl"
chmod 0444 "$fixture/cache/existing-1.0-py3-none-any.whl"
make --no-print-directory -C "$fixture" packages/wheelhouse \
    RUNNER=first_runner TARGET=cpu-x86_64 WHEELHOUSE=cache NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test > "$work/existing.log" 2>&1
[[ "$(stat -c '%a' "$fixture/cache/existing-1.0-py3-none-any.whl")" == 444 && \
   "$(<"$fixture/cache/existing-1.0-py3-none-any.whl")" == 'preserved existing bytes' ]] || {
    printf '%s\n' 'Existing readable wheel bytes or permissions were changed.' >&2
    exit 2
}
: > "$SELECTION_LOG"
if make --no-print-directory -C "$fixture" packages/wheelhouse \
    RUNNER=first_runner TARGET=added-target WHEELHOUSE=unsupported NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test \
    > "$work/unsupported.log" 2>&1; then
    printf '%s\n' 'An undeclared runner/target combination reached wheelhouse population.' >&2
    exit 2
fi
grep -Fq 'Cannot populate WHEELHOUSE' "$work/unsupported.log"
[[ ! -s "$SELECTION_LOG" && ! -e "$fixture/unsupported" ]]
if make --no-print-directory -C "$fixture" packages/wheelhouse \
    RUNNER=all TARGET=all WHEELHOUSE=/ NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test > "$work/root.log" 2>&1; then
    printf '%s\n' 'Filesystem-root WHEELHOUSE reached wheel download preparation.' >&2
    exit 2
fi
grep -Fq 'Cannot use the filesystem root' "$work/root.log"
[[ ! -s "$SELECTION_LOG" ]]
for kind in directory directory-symlink; do
    pool="$fixture/conflict-$kind"
    outside="$work/outside-$kind"
    mkdir -p "$pool" "$outside"
    if [[ "$kind" == directory ]]; then
        mkdir "$pool/probe-1.0-py3-none-any.whl"
    else
        ln -s "$outside" "$pool/probe-1.0-py3-none-any.whl"
    fi
    if make --no-print-directory -C "$fixture" packages/wheelhouse \
        RUNNER=all TARGET=all WHEELHOUSE="$pool" NETWORK_INTERFACE=system DOCKER_CONTEXT=selection-test > "$work/$kind.log" 2>&1; then
        printf '%s\n' 'A non-regular pool entry reached the downloader.' >&2
        exit 2
    fi
    grep -Fq 'Cannot prepare WHEELHOUSE: a package entry is not a regular file.' "$work/$kind.log"
    [[ ! -s "$SELECTION_LOG" ]]
    [[ ! -e "$pool/probe-1.0-py3-none-any.whl/probe-1.0-py3-none-any.whl" ]]
    [[ ! -e "$outside/probe-1.0-py3-none-any.whl" ]]
done
export CANCELLATION_WITNESS=1 CANCELLATION_STARTED="$work/started" CANCELLATION_REMOVED="$work/removed" CANCELLATION_PATHS="$work/paths"
export RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=first_runner
export TARGET_INPUT_ORIGIN='command line' TARGET_INPUT=cpu-x86_64
export WHEELHOUSE_INPUT_ORIGIN='command line' WHEELHOUSE_INPUT="$work/cancel-pool"
export NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
python3 - "$fixture" <<'PY'
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time

started = pathlib.Path(os.environ['CANCELLATION_STARTED'])
removed = pathlib.Path(os.environ['CANCELLATION_REMOVED'])
for fail_remove, resist in ((False, False), (True, False), (True, True)):
    started.unlink(missing_ok=True)
    removed.unlink(missing_ok=True)
    environment = os.environ.copy()
    environment['CANCELLATION_FAIL_REMOVE'] = str(int(fail_remove))
    environment['CANCELLATION_RESIST'] = str(int(resist))
    process = subprocess.Popen(['bash', 'scripts/download-wheels.sh'], cwd=sys.argv[1], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=environment, start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists(), 'download did not reach the attached Docker client'
        process.send_signal(signal.SIGTERM)
        if resist:
            time.sleep(0.2)
            process.send_signal(signal.SIGTERM)
        try:
            status = process.wait(timeout=10 if resist else 3)
        except subprocess.TimeoutExpired:
            raise AssertionError('download wrapper did not retire promptly after TERM')
        assert status == 143, status
        assert removed.exists(), 'owned container removal was not attempted'
        diagnostics = process.stderr.read().decode()
        paths = pathlib.Path(os.environ['CANCELLATION_PATHS']).read_text().splitlines()
        if fail_remove:
            assert 'exact container removal failed' in diagnostics
            assert pathlib.Path(paths[0]).is_dir()
            assert pathlib.Path(os.environ['WHEELHOUSE_INPUT']).is_dir()
            shutil.rmtree(paths[0])
        else:
            assert not pathlib.Path(paths[0]).exists()
            assert pathlib.Path(os.environ['WHEELHOUSE_INPUT']).is_dir()
            assert (pathlib.Path(os.environ['WHEELHOUSE_INPUT']) / 'probe-1.0-py3-none-any.whl').read_text().strip() == 'incomplete-wheel'
    finally:
        os.killpg(process.pid, signal.SIGKILL) if process.poll() is None else None
        process.wait()
started.unlink(missing_ok=True)
removed.unlink(missing_ok=True)
environment = os.environ.copy()
environment['CANCELLATION_ORPHAN'] = '1'
process = subprocess.run(['bash', 'scripts/download-wheels.sh'], cwd=sys.argv[1], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=environment, timeout=10)
assert process.returncode != 0, 'download accepted an attached client with a surviving descendant'
assert removed.exists(), 'owned container removal was not attempted after client leader exited'
assert (pathlib.Path(os.environ['WHEELHOUSE_INPUT']) / 'probe-1.0-py3-none-any.whl').read_text().strip() == 'incomplete-wheel'
PY
printf '%s\n' 'Wheelhouse choices discover new declarations and reject unsupported pairs before effects.'
