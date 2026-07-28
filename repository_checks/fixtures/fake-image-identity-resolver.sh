#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
    provider) printf '%s\n' "${FAKE_PROVIDER_IMAGE_ID:?}" ;;
    runner) printf '%s\n' "${FAKE_RUNNER_IMAGE_ID:?}" ;;
    *) exit 2 ;;
esac
