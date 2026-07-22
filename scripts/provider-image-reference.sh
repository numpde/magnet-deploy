#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own the canonical local reference shared by provider image publishers and
# consumers. Input identity remains owned by image-build-inputs.sh.

[[ $# -eq 1 ]] || {
    printf '%s\n' 'provider image reference requires one image input ID' >&2
    exit 2
}
readonly input_id=$1
[[ "$input_id" =~ ^sha256:([0-9a-f]{64})$ ]] || {
    printf '%s\n' \
        'provider image input ID must be sha256 followed by one lowercase digest' >&2
    exit 2
}

printf 'magnet-deploy/provider:inputs-%s\n' "${BASH_REMATCH[1]}"
