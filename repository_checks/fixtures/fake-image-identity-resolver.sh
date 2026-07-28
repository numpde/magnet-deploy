#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
    provider) printf '%s\n' "${FAKE_PROVIDER_IMAGE_ID:?}" ;;
    runner)
        while IFS='=' read -r runner image; do
            [[ "$runner" != "${4:-}" ]] || {
                printf '%s\n' "$image"
                exit 0
            }
        done <<< "${FAKE_RUNNER_IMAGE_IDS:-}"
        exit 2
        ;;
    *) exit 2 ;;
esac
