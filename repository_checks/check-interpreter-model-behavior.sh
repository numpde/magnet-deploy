#!/usr/bin/env bash
set -eu -o pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
temporary_root=$(mktemp -d)
trap 'rm -rf "$temporary_root"' EXIT
mkdir -p "$temporary_root/bin" "$temporary_root/interpreter-config"
cp "$repo_root/repository_checks/fixtures/fake-interpreter-lane-docker.sh" \
    "$temporary_root/bin/docker"
chmod 755 "$temporary_root/bin/docker"
unset IMPLEMENTATION MODE MOLECULE

docker_log="$temporary_root/docker.log"
diagnostic="$temporary_root/diagnostic"
fake_image=magnet-deploy/python-unit-test:local

run_lane() {
    make --no-print-directory -C "$repo_root" \
        interpreter/model-behavior \
        "CONFIG_DIR=$temporary_root/interpreter-config" \
        "PATH=$temporary_root/bin:$PATH" \
        "FAKE_DOCKER_LOG=$docker_log" \
        "FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$fake_image" "$@"
}

assert_last_command_contains() {
    local expected=$1
    local command
    command=$(tail -n 1 "$docker_log")
    [[ "$command" == *"$expected"* ]] || {
        printf '%s\n' "interpreter lane omitted expected argv: $expected" >&2
        return 2
    }
}

run_lane
assert_last_command_contains \
    /test-suites/model_behavior/run_e01_interpreter.py
assert_last_command_contains '--mode all'

: > "$docker_log"
run_lane IMPLEMENTATION=e02
assert_last_command_contains \
    /test-suites/model_behavior/run_e02_interpreter.py
assert_last_command_contains 'dst=/run/interpreter-config,readonly'
if tail -n 1 "$docker_log" | grep -Eq -- '--mode|--molecule'; then
    printf '%s\n' 'E02 interpreter lane received an E01-only selector.' >&2
    exit 2
fi

: > "$docker_log"
if IMPLEMENTATION=e02 run_lane > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'ambient IMPLEMENTATION unexpectedly selected a live suite' >&2
    exit 2
fi
grep -Fq 'IMPLEMENTATION must be set on the make command line.' "$diagnostic"
[[ ! -s "$docker_log" ]]

for rejected in 'IMPLEMENTATION=' 'IMPLEMENTATION=e02 MODE=all' \
    'IMPLEMENTATION=e02 MOLECULE='; do
    : > "$docker_log"
    read -r -a arguments <<< "$rejected"
    if run_lane "${arguments[@]}" > /dev/null 2> "$diagnostic"; then
        printf '%s\n' "invalid interpreter selectors passed: $rejected" >&2
        exit 2
    fi
    [[ ! -s "$docker_log" ]]
done
