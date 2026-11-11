#!/usr/bin/env bash
set -euo pipefail

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
repo="$work/repo"
mkdir -p "$repo/scripts" "$repo/dependencies" "$repo/containers/test" "$work/bin" "$work/pool" "$work/scratch"
cp scripts/test-base-build.sh scripts/image-operation-lock.sh scripts/stage-wheels.py scripts/acquisition-bootstrap.py "$repo/scripts/"
mkdir -p "$repo/bootstrap"
cp -a bootstrap/acquisition "$repo/bootstrap/"
cat > "$repo/scripts/operator-input.sh" <<'EOF'
resolve_wheelhouse_input() { printf -v "$1" '%s' "$WHEELHOUSE_INPUT"; }
# Scratch cleanup only: the shared map has separate contract coverage.
selected_engine_identity_map() {
    [[ $# -eq 6 && "$5" == 0 && "$6" == 0 ]] || return 2
    printf '%s\t%s\t0\t0\n' "$3" "$4"
}
EOF
cat > "$repo/scripts/test-base-image.sh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$TEST_BASE_IMAGE"
EOF
chmod +x "$repo/scripts/test-base-image.sh"
cat > "$repo/scripts/provider-wheel-report.py" <<'EOF'
import os, pathlib, shutil, sys
if len(sys.argv) > 1 and sys.argv[1] == 'tool':
    shutil.copyfile(os.environ['FAKE_WHEELHOUSE_TOOL'], pathlib.Path(sys.argv[4]))
EOF
cat > "$work/tool.py" <<'EOF'
import sys
if sys.argv[1] == 'report':
    print('[]')
elif sys.argv[1] == 'stream':
    print('fixture stream')
EOF
cat > "$work/bin/docker" <<'EOF'
#!/usr/bin/env bash
set -eu
[[ "$1" == --host ]]
shift 2
case "$1" in
    run) printf '{"install":[]}\n' ;;
    build)
        cat >/dev/null
        target='' receipt=''
        while [[ $# != 0 ]]; do
            case "$1" in
                --target) shift; target=$1 ;;
                --iidfile) shift; receipt=$1 ;;
            esac
            shift
        done
        if [[ $target == installer ]]; then printf 'sha256:%064d\n' 1 > "$receipt"; exit 0; fi
        exit 7 ;;

    *) exit 90 ;;
esac
EOF
chmod +x "$work/bin/docker"
cat > "$work/bin/rm" <<'EOF'
#!/usr/bin/env bash
if [[ ${FAKE_RM_FAIL:-0} == 1 && "$*" == *"$TMPDIR/tmp."* ]]; then exit 13; fi
exec /bin/rm "$@"
EOF
chmod +x "$work/bin/rm"
printf 'FROM docker.io/library/python:fixture@sha256:%064d\n' 1 > "$repo/containers/test/Dockerfile.base"
cp pyproject.toml requirements.lock "$repo/"
cp dependencies/provider-core-release.json dependencies/provider-core-api.lock "$repo/dependencies/"
touch "$repo/wheelhouse-tool-release.json"

status=0
(cd "$repo" && env PATH="$work/bin:$PATH" TMPDIR="$work/scratch" \
    DOCKER_HOST=unix:///fixture.sock MAGNET_DOCKER_ENDPOINT=unix:///fixture.sock \
    WHEELHOUSE_INPUT="$work/pool" PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN=undefined \
    IMAGE_PLATFORM=linux/amd64 TEST_BASE_IMAGE="test-base:fixture" \
    FAKE_WHEELHOUSE_TOOL="$work/tool.py" bash scripts/test-base-build.sh) > "$work/output" 2>&1 || status=$?
[[ $status == 1 ]] && grep -q 'stream status 0, Docker status 7' "$work/output" && \
    [[ -z "$(find "$work/scratch" -mindepth 1 -print -quit)" ]] || {
    cat "$work/output" >&2
    printf '%s\n' 'A settled test-base build failure did not remove its private inputs.' >&2
    exit 1
}

status=0
(cd "$repo" && env PATH="$work/bin:$PATH" TMPDIR="$work/scratch" FAKE_RM_FAIL=1 \
    DOCKER_HOST=unix:///fixture.sock MAGNET_DOCKER_ENDPOINT=unix:///fixture.sock \
    WHEELHOUSE_INPUT="$work/pool" PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN=undefined \
    IMAGE_PLATFORM=linux/amd64 TEST_BASE_IMAGE="test-base:fixture" \
    FAKE_WHEELHOUSE_TOOL="$work/tool.py" bash scripts/test-base-build.sh) > "$work/output" 2>&1 || status=$?
[[ $status == 1 ]] && grep -q 'stream status 0, Docker status 7' "$work/output" && \
    grep -q 'Could not remove test-base temporary inputs' "$work/output" || {
    cat "$work/output" >&2
    printf '%s\n' 'Scratch cleanup failure did not retain the build failure and cleanup evidence.' >&2
    exit 1
}
