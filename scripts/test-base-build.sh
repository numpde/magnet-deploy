#!/usr/bin/env bash
set -euo pipefail

source scripts/image-operation-lock.sh
hold_image_operation_lock "$(pwd -P)"
source scripts/operator-input.sh
repo_root=$(pwd -P)
exec {test_base_lock}< containers/test/Dockerfile.base
flock --exclusive --wait 60 "$test_base_lock" || {
    printf '%s\n' 'Cannot build the test base: another test-base build holds its lock; retry after it finishes.' >&2
    exit 2
}
wheelhouse='' bundle=''
[[ "${WHEELHOUSE_INPUT:-}" != *','* && "${WHEELHOUSE_INPUT:-}" != *$'\n'* && "${WHEELHOUSE_INPUT:-}" != *$'\r'* ]] || {
    printf '%s\n' 'Cannot build the test base: WHEELHOUSE cannot contain commas or line breaks.' >&2
    exit 2
}
resolve_wheelhouse_input wheelhouse
if [[ "${PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN:-undefined}" != undefined ]]; then
    resolve_operator_input bundle PROVIDER_CORE_ARTIFACTS \
        "${PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN}" "${PROVIDER_CORE_ARTIFACTS_INPUT}"
    [[ "$bundle" != *','* && "$bundle" != *$'\n'* && "$bundle" != *$'\r'* ]] || {
        printf '%s\n' 'Cannot build the test base: PROVIDER_CORE_ARTIFACTS cannot contain commas or line breaks.' >&2
        exit 2
    }
    [[ -d "$bundle" && ! -L "$bundle" ]] || {
        printf '%s\n' 'Cannot build the test base: PROVIDER_CORE_ARTIFACTS must be a directory.' >&2
        exit 2
    }
    bundle=$(realpath -e -- "$bundle")
fi
[[ -d "$wheelhouse" && ! -L "$wheelhouse" && "$wheelhouse" != *','* && "$bundle" != *','* && \
    "$wheelhouse" != *$'\n'* && "$wheelhouse" != *$'\r'* && "$bundle" != *$'\n'* && "$bundle" != *$'\r'* ]] || {
    printf '%s\n' 'Cannot build the test base: select readable directories without commas or line breaks for the wheelhouse and SDK bundle.' >&2
    exit 2
}
revision=$(git -C "$repo_root" rev-parse HEAD)
run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation build --profile test-base \
    --engine "$MAGNET_DOCKER_ENDPOINT" --revision "$revision" --wheelhouse "$wheelhouse" --output images.json)
work="$run/inputs"
printf 'Test-base build record: %s\n' "$run" >&2
umask 077
retain=0
cleanup() {
    local status=$?
    if [[ "$retain" != 0 ]]; then
        printf 'Test-base inputs were retained because %s retirement is uncertain: %s\n' "$retain" "$work" >&2
        if [[ "$retain" == worker && -r "$work/worker.cid" ]]; then
            worker_id=$(cat "$work/worker.cid")
            if [[ "$worker_id" =~ ^[0-9a-f]{64}$ ]]; then
                printf 'Selection worker container ID: %s\n' "$worker_id" >&2
            fi
        fi
    elif (( status != 0 )); then
        if ! python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status"; then
            printf 'Could not publish the settled test-base failure; inspect %s.\n' "$run" >&2
        fi
    fi
    exit "$status"
}
trap cleanup EXIT
mkdir -p "$work/source/scripts" "$work/source/dependencies"
cp pyproject.toml requirements.lock "$work/source/"
cp dependencies/provider-core-api.lock dependencies/provider-core-release.json "$work/source/dependencies/"
cp wheelhouse-tool-release.json "$work/source/"
cp scripts/stage-wheels.py scripts/provider-wheel-report.py "$work/source/scripts/"
cp containers/test/Dockerfile.base "$work/source/Dockerfile"
python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir make/bootstrap/acquisition
mkdir -p "$work/source/make/bootstrap"
cp -a make/bootstrap/acquisition "$work/source/make/bootstrap/"
[[ "$(scripts/test-base-image.sh)" == "$TEST_BASE_IMAGE" ]] && \
    cmp -s requirements.lock "$work/source/requirements.lock" && \
    cmp -s dependencies/provider-core-api.lock "$work/source/dependencies/provider-core-api.lock" && \
    cmp -s dependencies/provider-core-release.json "$work/source/dependencies/provider-core-release.json" && \
    cmp -s containers/test/Dockerfile.base "$work/source/Dockerfile" || {
        printf '%s\n' 'Cannot build the test base: its inputs changed during capture; retry from a stable checkout.' >&2
        exit 2
    }
# Verify the complete captured closure using the previously admitted updater.
python3 -I -S -B "$repo_root/make/bootstrap/acquisition/acquisition_tool/source_update.py" verify \
    --source-dir "$work/source/make/bootstrap/acquisition"
python3 -I -B "$work/source/scripts/stage-wheels.py" verify "$work/source" >/dev/null
pin=$(python3 -I -B - "$work/source/scripts/stage-wheels.py" "$work/source/dependencies/provider-core-release.json" 2>/dev/null <<'PY'
import pathlib, runpy, sys
pin = runpy.run_path(sys.argv[1])['read_release'](pathlib.Path(sys.argv[2]))
print(pin['version'], pin['wheel_sha256'])
PY
) || { printf '%s\n' 'Cannot build the test base: the captured SDK release pin is invalid.' >&2; exit 2; }
read -r version digest extra <<< "$pin"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$digest" =~ ^[0-9a-f]{64}$ && -z "${extra:-}" ]] || {
    printf '%s\n' 'Cannot build the test base: the captured SDK release pin is invalid.' >&2
    exit 2
}
wheel="provider_core-${version}-py3-none-any.whl"
bundle_args=() report_args=()
if [[ -n "$bundle" ]]; then
    [[ -f "$bundle/$wheel" && ! -L "$bundle/$wheel" ]] || {
        printf '%s\n' 'Cannot build the test base: the selected SDK bundle does not contain its pinned regular wheel.' >&2
        exit 2
    }
    python3 -I -B - "$work/source/scripts/stage-wheels.py" "$bundle/$wheel" "$digest" 2>/dev/null <<'PY' || {
import hashlib, pathlib, runpy, sys
regular_file = runpy.run_path(sys.argv[1])['regular_file']
with regular_file(pathlib.Path(sys.argv[2])) as wheel:
    if hashlib.file_digest(wheel, 'sha256').hexdigest() != sys.argv[3]:
        raise ValueError('SDK wheel differs from release')
PY
        printf '%s\n' 'Cannot build the test base: the selected SDK bundle wheel is unreadable or differs from its release pin.' >&2
        exit 2
    }
    bundle_args=(--mount "type=bind,src=$bundle/$wheel,dst=/bundle/$wheel,readonly")
    report_args=(bundle "$wheel" "$digest")
fi
tool="$work/wheelhouse-tool.pyz"
python3 -I -B "$work/source/scripts/provider-wheel-report.py" tool "$wheelhouse" "$work/source/wheelhouse-tool-release.json" "$tool"
image=$(awk '$1 == "FROM" && $2 ~ /^docker.io\/library\/python:/ {print $2}' "$work/source/Dockerfile")
[[ "$image" =~ ^docker\.io/library/python:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}$ ]] || {
    printf '%s\n' 'Cannot build the test base: its Python base is not pinned by digest.' >&2
    exit 2
}
retain=build
prepare_installer_image "$work/source" Dockerfile \
    make/bootstrap/acquisition/acquisition_tool/installer "$work/installer-image-id" "$IMAGE_PLATFORM" \
    > "$run/logs/installer.log" 2>&1 || { status=$?; cat "$run/logs/installer.log" >&2; exit "$status"; }
image=$installer_image
retain=0
identity=()
selected_engine_identity_map identity "$image" 'test-base wheel selection' \
    "$(id -u)" "$(id -g)" 0 0 || exit $?
worker_uid=${identity[0]} worker_gid=${identity[1]}
[[ "$worker_uid" =~ ^(0|[1-9][0-9]*)$ && "$worker_gid" =~ ^(0|[1-9][0-9]*)$ ]] || {
    printf '%s\n' 'Cannot select test-base wheels: the selected engine returned an invalid operator identity.' >&2
    exit 2
}
retain=worker
status=0
timeout --foreground --kill-after=30s 10m docker --host "$MAGNET_DOCKER_ENDPOINT" run --rm \
    --cidfile "$work/worker.cid" --pull=never --network=none --read-only \
    --user "$worker_uid:$worker_gid" --cap-drop=ALL --security-opt=no-new-privileges \
    --tmpfs /tmp:rw,nosuid,nodev,mode=1777 --platform "$IMAGE_PLATFORM" \
    --mount "type=bind,src=$wheelhouse,dst=/pool,readonly" \
    --mount "type=bind,src=$work/source/requirements.lock,dst=/input/requirements.lock,readonly" \
    --mount "type=bind,src=$work/source/dependencies/provider-core-api.lock,dst=/input/dependencies/provider-core-api.lock,readonly" \
    --mount "type=bind,src=$work/source/scripts/provider-wheel-report.py,dst=/input/report.py,readonly" \
    "${bundle_args[@]}" "$image" python -I -B /input/report.py "${report_args[@]}" > "$work/report.json" || status=$?
if (( status != 0 )); then
    printf 'Cannot select test-base wheels: the offline worker failed (status %s); its retirement is unconfirmed. No image was tagged.\n' "$status" >&2
    exit "$status"
fi
retain=0
status=0
python3 -I -B - "$work" "$bundle" "$wheel" "$digest" 2>/dev/null <<'PY' || status=$?
import hashlib, json, pathlib, sys
root, bundle, wheel, digest = sys.argv[1:]
root = pathlib.Path(root)
report = json.loads((root / 'report.json').read_text())
items = report['install']
if bundle:
    selected = [item for item in items if item['download_info']['url'] == 'file:///bundle/' + wheel]
    if len(selected) != 1 or selected[0]['download_info']['archive_info']['hashes']['sha256'] != digest:
        raise ValueError('SDK bundle was not selected')
    report['install'] = [item for item in items if item is not selected[0]]
(root / 'pool-report.json').write_text(json.dumps(report))
sources = []
for name in ('Dockerfile', 'requirements.lock', 'dependencies/provider-core-api.lock', 'make/bootstrap/acquisition/type_requirements.py'):
    path = root / 'source' / name
    sources.append({'path': str(path), 'destination': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'executable': bool(path.stat().st_mode & 0o111)})
for path in sorted((root / 'source/make/bootstrap/acquisition/acquisition_tool/installer').rglob('*')):
    if path.is_file():
        sources.append({'path': str(path), 'destination': path.relative_to(root / 'source').as_posix(),
                        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                        'executable': bool(path.stat().st_mode & 0o111)})
if bundle:
    path = pathlib.Path(bundle) / wheel
    sources.append({'path': str(path), 'destination': '.wheelhouse/' + wheel, 'sha256': digest,
                    'executable': bool(path.stat().st_mode & 0o111)})
(root / 'sources.json').write_text(json.dumps(sources))
PY
(( status == 0 )) || {
    printf '%s\n' 'Cannot select test-base wheels: the offline report does not match the selected SDK source.' >&2
    exit 2
}
python3 -I -B -S "$tool" report --report "$work/pool-report.json" --pool /pool --directory .wheelhouse > "$work/selection.json"
if [[ -z "$bundle" ]]; then
    python3 -I -B "$work/source/scripts/provider-wheel-report.py" verify "$work/source" "$work/selection.json"
fi
retain=build
set +e
python3 -I -B -S "$tool" stream --pool "$wheelhouse" --source-allowlist "$work/sources.json" --manifest "$work/selection.json" | \
    timeout --foreground --kill-after=30s 10m docker --host "$MAGNET_DOCKER_ENDPOINT" build \
        --pull=false --network none --iidfile "$work/image-id" --file Dockerfile - \
        > "$run/logs/build.log" 2>&1
statuses=("${PIPESTATUS[@]}")
set -e
# A timeout or signal ends the client without settling backend image effects.
if (( statuses[1] < 124 )); then retain=0; fi
if (( statuses[0] != 0 || statuses[1] != 0 )); then
    cat "$run/logs/build.log" >&2
    printf 'Cannot build the test base: stream status %s, Docker status %s; no image was tagged.\n' "${statuses[0]}" "${statuses[1]}" >&2
    exit 1
fi
image_id=$(cat "$work/image-id")
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || { printf '%s\n' 'Cannot verify the test base: Docker returned an invalid image ID.' >&2; exit 2; }
observed=$(docker --host "$MAGNET_DOCKER_ENDPOINT" image inspect --format '{{.Id}} {{index .Config.Labels "io.magnet.image.role"}}' "$image_id")
[[ "$observed" == "$image_id test-base" ]] || { printf '%s\n' 'Cannot verify the test base: its image identity or role is incorrect.' >&2; exit 2; }
docker --host "$MAGNET_DOCKER_ENDPOINT" tag "$image_id" "$TEST_BASE_IMAGE"
[[ "$(docker --host "$MAGNET_DOCKER_ENDPOINT" image inspect --format '{{.Id}}' "$TEST_BASE_IMAGE")" == "$image_id" ]] || {
    printf '%s\n' 'Cannot verify the test-base tag: it no longer selects the built image.' >&2
    exit 2
}
python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" publish "$run" --image-id-file "$work/image-id" --tag "$TEST_BASE_IMAGE"
printf 'Built and verified %s (%s).\n' "$TEST_BASE_IMAGE" "$image_id"
