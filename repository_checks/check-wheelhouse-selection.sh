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
mkdir -p "$fixture/scripts" "$fixture/dependencies" "$fixture/containers/test" "$fixture/containers/provider" "$fixture/containers/runner-lock" "$work/bin"
mkdir -p "$fixture/make/bootstrap/acquisition/acquisition_tool"
cp -a "$source_root/make/bootstrap/acquisition/acquisition_tool/installer" \
    "$fixture/make/bootstrap/acquisition/acquisition_tool/"
cp "$source_root/Makefile" "$source_root/pyproject.toml" "$source_root/requirements.lock" \
    "$source_root/wheelhouse-tool-release.json" "$fixture/"
cp "$source_root/dependencies/provider-core-api.lock" "$source_root/dependencies/provider-core-native.lock" \
    "$source_root/dependencies/provider-core-release.json" "$fixture/dependencies/"
cp "$source_root/containers/test/Dockerfile.base" "$fixture/containers/test/"
cp "$source_root/containers/provider/Dockerfile" "$fixture/containers/provider/"
cp "$source_root/containers/runner-lock/torch-sources.json" "$fixture/containers/runner-lock/"
for name in operator-input.sh image-operation-lock.sh list-runner-targets.sh download-wheels.sh download-wheels.py acquire-wheelhouse-tool.py provider-wheel-report.py stage-wheels.py test-base-image.sh select-docker-endpoint.py; do
    cp "$source_root/scripts/$name" "$fixture/scripts/"
done

# This stand-in exercises only Magnet's selection and pool contract. Container
# ownership, cancellation and retirement are tested by the shared owner.
cat > "$fixture/make/bootstrap/acquisition/acquisition_tool/source_update.py" <<'PYOWNER'
# Archive verification has its own test suite.
PYOWNER
cat > "$fixture/make/bootstrap/acquisition/acquisition_tool/owner.sh" <<'SHOWNER'
acquisition_scope() (
    local receipt='' status
    while [[ $# -gt 0 && $1 != -- ]]; do
        [[ $1 != --retired-receipt ]] || receipt=$2
        shift 2
    done
    shift
    if "$@"; then status=0; else status=$?; fi
    printf 'retired\n' > "$receipt"
    return "$status"
)
acquisition_set_route() { :; }
acquisition_worker() {
    [[ "$1 $2" == '--timeout 21600' ]] || return 91
    local phase=$3 result_name=$4 create_name=$6 app_name=$7 input='' pool='' item
    local -n create_ref=$create_name app_ref=$app_name
    for item in "${create_ref[@]}"; do
        if [[ "$item" == type=bind,src=*,dst=/input,readonly ]]; then
            input=${item#type=bind,src=}; input=${input%,dst=/input,readonly}
        elif [[ "$item" == type=bind,src=*,dst=/pool* ]]; then
            pool=${item#type=bind,src=}; pool=${pool%%,dst=/pool*}
        fi
    done
    [[ -d "$input" && -d "$pool" ]] || return 92
    if [[ "$phase" == offline ]]; then
        [[ " ${create_ref[*]} " == *'dst=/pool,readonly '* ]] || return 93
        printf '%s %s\n' "${app_ref[5]}" "$(head -1 "$input/requirements.lock")" >> "$SELECTION_LOG"
        if [[ ${FAKE_CHECK_MISSING:-0} == 1 && ( ! -e "$FAKE_IDENTITY_STATE/acquired" || ${FAKE_CHECK_STILL_MISSING:-0} == 1 ) ]]; then
            printf -v "$result_name" '%s' 3
        else
            printf -v "$result_name" '%s' 0
        fi
    else
        [[ " ${create_ref[*]} " == *'dst=/pool '* ]] || return 94
        printf 'acquire\n' >> "$FAKE_IDENTITY_STATE/network-used"
        printf 'complete-wheel-bytes\n' > "$pool/probe-1.0-py3-none-any.whl"
        touch "$FAKE_IDENTITY_STATE/acquired"
        printf -v "$result_name" '%s' 0
    fi
}
SHOWNER
cat > "$work/bin/docker" <<'SHDOCKER'
#!/usr/bin/env bash
if [[ "$1 ${2:-}" == 'context ls' ]]; then
    printf '%s\t%s\n' selection-test unix:///tmp/magnet-wheelhouse-selection.sock
    exit 0
fi
if [[ "$1 ${2:-} ${3:-}" == '--host unix:///tmp/magnet-wheelhouse-selection.sock build' && \
      " $* " == *' --target installer '* ]]; then
    exec "$FAKE_INSTALLER_DOCKER" "$@"
fi
printf 'Unexpected Docker operation in selection fixture: %s\n' "$1" >&2
exit 2
SHDOCKER
chmod 0755 "$work/bin/docker"
export PATH="$work/bin:$PATH" SELECTION_LOG="$work/selection.log"
export FAKE_INSTALLER_DOCKER="$source_root/repository_checks/fixtures/fake-docker.sh"
export SHELL=/bin/bash
export DOCKER_HOST=unix:///tmp/magnet-wheelhouse-selection.sock
export MAGNET_DOCKER_ENDPOINT="$DOCKER_HOST"
: > "$SELECTION_LOG"

declare_pair() {
    local runner=$1 target=$2 directory="$fixture/models/$1/runner"
    mkdir -p "$directory/targets/$target"
    printf '[project]\nname = "%s"\n' "$runner" > "$directory/pyproject.toml"
    cp "$source_root/models/e_01_jvae_nmrexp/runner/build-requirements.lock" "$directory/"
    cp "$source_root/models/e_01_jvae_nmrexp/runner/Dockerfile.runner" "$directory/"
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
if printf '1\n1\n' | timeout 20s script --quiet --return --command "$command" /dev/null > "$work/menu.log"; then
    :
else
    menu_status=$?
    cat "$work/menu.log" >&2
    exit "$menu_status"
fi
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
# Shared-owner cancellation and Engine retirement are exercised by the SDK's
# acquisition scope tests; the local adapter covers missing retirement receipts.
printf '%s\n' 'Wheelhouse choices discover new declarations and reject unsupported pairs before effects.'
