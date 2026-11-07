#!/usr/bin/env bash
set -eu -o pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
temporary_root=$(mktemp -d)
trap 'rm -rf "$temporary_root"' EXIT
mkdir -p "$temporary_root/bin" "$temporary_root/interpreter-config"
cp "$repo_root/repository_checks/fixtures/fake-interpreter-lane-docker.sh" \
    "$temporary_root/bin/docker"
chmod 755 "$temporary_root/bin/docker"
unset IMPLEMENTATION MODE CASE ENDPOINT CONTINUE_ON_TRANSPORT_FAILURE REPEATS SHOW_MODEL_OUTPUT LIST REQUEST_TIMEOUT_SECONDS INTERPRETATION_TIMEOUT_SECONDS

docker_log="$temporary_root/docker.log"
diagnostic="$temporary_root/diagnostic"
fake_image=magnet-deploy/python-unit-test:local

run_make() {
    make --no-print-directory -C "$repo_root" \
        interpreter/model-behavior \
        "PATH=$temporary_root/bin:$PATH" \
        "FAKE_DOCKER_LOG=$docker_log" \
        "FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$fake_image" \
        DOCKER_CONTEXT=interpreter-test "$@"
}

run_lane() {
    run_make "CONFIG_DIR=$temporary_root/interpreter-config" "$@"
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

run_lane > "$temporary_root/initial-run.out" 2> "$diagnostic"
if [[ -s "$diagnostic" ]] || ! grep -Fq \
    'Retired 0 obsolete owned images; current, selected and container-referenced images were preserved.' \
    "$temporary_root/initial-run.out"; then
    cat "$diagnostic" >&2
    printf '%s\n' 'Interpreter selector fixture did not complete clean image retirement.' >&2
    exit 2
fi
for invocation in \
    'ps --all --quiet --no-trunc' \
    'image ls --all --quiet --no-trunc --filter label=io.magnet.image.input-id' \
    'image ls --all --quiet --no-trunc --filter label=io.magnet.image.role'; do
    grep -Fq -- "$invocation" "$docker_log" || {
        printf '%s\n' "Interpreter fixture omitted retirement inventory: $invocation" >&2
        exit 2
    }
done
assert_last_command_contains \
    /test-suites/model_behavior/run_interpreter.py
assert_last_command_contains '--implementation e01'
assert_last_command_contains '--mode all'
assert_last_command_contains '--interpretation-timeout-seconds 240'
assert_last_command_contains '--show-model-output'
assert_last_command_contains '--network host'
assert_last_command_contains 'dst=/run/interpreter-config,readonly'

if tail -n 1 "$docker_log" | grep -Fq -- '--continue-on-transport-failure'; then
    printf '%s\n' 'default interpreter lane unexpectedly continued after transport failure' >&2
    exit 2
fi
: > "$docker_log"
run_lane CONTINUE_ON_TRANSPORT_FAILURE=1
assert_last_command_contains '--continue-on-transport-failure'
: > "$docker_log"
if CONTINUE_ON_TRANSPORT_FAILURE=1 run_lane > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'ambient continuation policy unexpectedly accepted' >&2
    exit 2
fi
grep -Fq 'CONTINUE_ON_TRANSPORT_FAILURE must be set on the make command line.' "$diagnostic"
[[ ! -s "$docker_log" ]]

: > "$docker_log"
run_lane IMPLEMENTATION=e02
assert_last_command_contains \
    /test-suites/model_behavior/run_interpreter.py
assert_last_command_contains '--implementation e02'
assert_last_command_contains '--mode all'
assert_last_command_contains '--show-model-output'
assert_last_command_contains 'dst=/run/interpreter-config,readonly'

: > "$docker_log"
run_lane IMPLEMENTATION=g01
assert_last_command_contains '--implementation g01'
assert_last_command_contains 'dst=/run/interpreter-config,readonly'

: > "$docker_log"
run_lane IMPLEMENTATION=g01 ENDPOINT=proart-llm-2-gemma-4-12b
assert_last_command_contains '--endpoint proart-llm-2-gemma-4-12b'

: > "$docker_log"
if ENDPOINT=fixture run_lane > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'ambient ENDPOINT unexpectedly selected an endpoint' >&2
    exit 2
fi
grep -Fq 'ENDPOINT must be set on the make command line.' "$diagnostic"
[[ ! -s "$docker_log" ]]

: > "$docker_log"
literal_endpoint='ENDPOINT=$(shell touch '"$temporary_root"'/expanded)'
if run_lane "$literal_endpoint" > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'Make syntax unexpectedly passed endpoint validation' >&2
    exit 2
fi
[[ ! -e "$temporary_root/expanded" && ! -s "$docker_log" ]]
grep -Fq 'Cannot select interpreter endpoint:' "$diagnostic"

: > "$docker_log"
run_lane SHOW_MODEL_OUTPUT=0
assert_last_command_contains '--hide-model-output'
if tail -n 1 "$docker_log" | grep -Fq -- '--show-model-output'; then
    printf '%s\n' 'quiet interpreter lane unexpectedly enabled model output.' >&2
    exit 2
fi

: > "$docker_log"
run_lane INTERPRETATION_TIMEOUT_SECONDS=600
assert_last_command_contains '--interpretation-timeout-seconds 600'

for variable in INTERPRETATION_TIMEOUT_SECONDS; do
    : > "$docker_log"
    if env "$variable=90" make --no-print-directory -C "$repo_root" \
        interpreter/model-behavior "PATH=$temporary_root/bin:$PATH" \
        "FAKE_DOCKER_LOG=$docker_log" DOCKER_CONTEXT=interpreter-test \
        > /dev/null 2> "$diagnostic"; then
        printf '%s\n' "ambient $variable unexpectedly accepted" >&2
        exit 2
    fi
    grep -Fq "$variable must be set on the make command line." "$diagnostic"
    [[ ! -s "$docker_log" ]]
done

: > "$docker_log"
if run_lane REQUEST_TIMEOUT_SECONDS=90 > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'obsolete request deadline unexpectedly accepted' >&2
    exit 2
fi
grep -Fq 'REQUEST_TIMEOUT_SECONDS is no longer supported.' "$diagnostic"
[[ ! -s "$docker_log" ]]

: > "$docker_log"
run_make IMPLEMENTATION=e02 LIST=1 CASE=zero_j_coupling MODE=normal ENDPOINT=unknown
assert_last_command_contains \
    /test-suites/model_behavior/run_interpreter.py
assert_last_command_contains '--implementation e02'
assert_last_command_contains '--case zero_j_coupling'
assert_last_command_contains '--mode normal'
assert_last_command_contains '--network none'
assert_last_command_contains '--list'
assert_last_command_contains '--endpoint unknown'
if tail -n 1 "$docker_log" | grep -Fq -- '/run/interpreter-config'; then
    printf '%s\n' 'LIST=1 unexpectedly mounted interpreter credentials.' >&2
    exit 2
fi

: > "$docker_log"
if IMPLEMENTATION=e02 run_lane > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'ambient IMPLEMENTATION unexpectedly selected a live suite' >&2
    exit 2
fi
grep -Fq 'IMPLEMENTATION must be set on the make command line.' "$diagnostic"
[[ ! -s "$docker_log" ]]

for rejected in 'IMPLEMENTATION=' \
    'ENDPOINT=' 'ENDPOINT=../escape' \
    'CONTINUE_ON_TRANSPORT_FAILURE=' 'CONTINUE_ON_TRANSPORT_FAILURE=2' \
    'LIST=' 'LIST=2' 'MODE=repair' 'REPEATS=0' 'SHOW_MODEL_OUTPUT=' \
    'CASE=../escape' 'INTERPRETATION_TIMEOUT_SECONDS=0' \
    'INTERPRETATION_TIMEOUT_SECONDS=1.5' \
    'INTERPRETATION_TIMEOUT_SECONDS=3601'; do
    : > "$docker_log"
    read -r -a arguments <<< "$rejected"
    if run_lane "${arguments[@]}" > /dev/null 2> "$diagnostic"; then
        printf '%s\n' "invalid interpreter selectors passed: $rejected" >&2
        exit 2
    fi
    [[ ! -s "$docker_log" ]]
done

: > "$docker_log"
if LIST=1 run_lane > /dev/null 2> "$diagnostic"; then
    printf '%s\n' 'ambient LIST unexpectedly selected an offline suite' >&2
    exit 2
fi
grep -Fq 'LIST must be set on the make command line.' "$diagnostic"
[[ ! -s "$docker_log" ]]
