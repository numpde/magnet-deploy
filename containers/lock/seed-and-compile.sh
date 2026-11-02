#!/bin/sh
set -eu

cp /seed/requirements.lock /out/requirements.lock
exec uv "$@"
