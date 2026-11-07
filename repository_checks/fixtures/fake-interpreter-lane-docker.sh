#!/bin/sh
set -eu

if [ "${1:-} ${2:-}" = 'context ls' ]; then
    printf '%s\t%s\n' interpreter-test unix:///tmp/magnet-interpreter-test.sock
    exit 0
fi

printf '%s\n' "$*" >> "${FAKE_DOCKER_LOG:?set FAKE_DOCKER_LOG}"

if [ "${1:-}" = --host ] && [ "${2:-}" = "${DOCKER_HOST:-}" ]; then
    shift 2
fi

if [ "${1:-}" = image ] && [ "${2:-}" = inspect ]; then
    printf '%s\n' \
        sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
    exit 0
fi

# The interpreter proof uses a fake Engine with no owned images or containers.
# The checkout's real retirement boundary must be able to inspect that empty
# inventory, including pinned image IDs retained by deployment recipes.
case "$*" in
    'ps --all --quiet --no-trunc' | \
    'image ls --all --quiet --no-trunc --filter label=io.magnet.image.input-id' | \
    'image ls --all --quiet --no-trunc --filter label=io.magnet.image.role')
        exit 0 ;;
esac

if [ "${1:-}" = compose ]; then
    case " $* " in
        *' config --no-interpolate --images '*)
            printf '%s\n' \
                sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
            exit 0
            ;;
        *' config --images '*)
            printf '%s\n' \
                "${FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT:?set fake image}"
            exit 0
            ;;
        *' config --quiet '|*' build python-unit-test-runner '*)
            exit 0
            ;;
    esac
fi

if [ "${1:-}" = run ]; then
    exit 0
fi

printf '%s\n' "unexpected fake docker invocation: $*" >&2
exit 97
