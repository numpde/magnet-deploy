#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=c0d341eeb9aa29a29638473df21e323eb040cb6a
export MAGNET_CLOSURE_EXPECTED_SHA256=aea8a4e08608497f062b27dbbb733c33067ce9adb746b69ae88e4c9c9a3e6b89
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=96af5953d7ada749e092eff329b722793bddddc389adc0440672c6d46b0fa53c
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
