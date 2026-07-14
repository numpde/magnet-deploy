#!/usr/bin/env bash
set -euo pipefail

readonly target_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
exec "$target_root/../../checkpoint-inference-check.sh" cpu-x86_64
