#!/bin/sh
set -eu

if [ -n "${FAKE_DOCKER_MARKER:-}" ]; then
    : > "$FAKE_DOCKER_MARKER"
fi
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
    printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
fi

case " $* " in
    *" run "*)
        if [ "${FAKE_EXPECT_LOCK_ABSENT:-0}" -eq 1 ] &&
            [ -e "$RUNNER_LOCK_OUTPUT/requirements.lock" ]; then
            exit 8
        fi
        if [ -n "${FAKE_EXPECT_LOCK:-}" ] &&
            [ "$(cat "$RUNNER_LOCK_OUTPUT/requirements.lock")" != "$FAKE_EXPECT_LOCK" ]; then
            exit 8
        fi
        if [ "${FAKE_DOCKER_RUN_STATUS:-0}" -ne 0 ]; then
            exit "$FAKE_DOCKER_RUN_STATUS"
        fi
        printf '%s' "${FAKE_LOCK:-}" > "$RUNNER_LOCK_OUTPUT/requirements.lock"
        ;;
    *" down --remove-orphans "*)
        exit "${FAKE_DOCKER_DOWN_STATUS:-0}"
        ;;
esac
