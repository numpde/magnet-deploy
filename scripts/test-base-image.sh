#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
key=$(sha256sum containers/test/Dockerfile.base requirements.lock dependencies/provider-core-api.lock dependencies/provider-core-release.json | sha256sum)
printf 'magnet-deploy/python-test-base:%s\n' "${key%% *}"
