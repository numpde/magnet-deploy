#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
key=$(sha256sum containers/test/Dockerfile.base requirements.lock dependencies/provider-core-api.lock dependencies/provider-core-release.json make/bootstrap/acquisition/type_requirements.py make/bootstrap/acquisition/acquisition_tool/installer/tools/*.py make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json make/bootstrap/acquisition/acquisition_tool/installer/wheels/*.whl | sha256sum)
printf 'magnet-deploy/python-test-base:%s\n' "${key%% *}"
