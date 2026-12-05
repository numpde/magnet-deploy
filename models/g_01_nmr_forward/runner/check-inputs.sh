#!/usr/bin/env bash
set -euo pipefail
model_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
cd -- "$model_root"
sha256sum --check --strict magnet-closure.sha256
sha256sum --check --strict runner/release/artifacts.sha256
