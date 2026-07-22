#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own canonical input-selected references for deployable provider and runner
# images. Input identity remains owned by image-build-inputs.sh; this helper
# only maps that identity and validated runner coordinates to a Docker name.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -ge 1 ]] || fail \
    "usage: $0 provider <image-input-id> | runner <image-input-id> <runner> <target>"
readonly role=$1
case "$role" in
    provider)
        [[ $# -eq 2 ]] || fail \
            'provider image reference requires one image input ID'
        readonly input_id=$2
        readonly repository=magnet-deploy/provider
        ;;
    runner)
        [[ $# -eq 4 ]] || fail \
            'runner image reference requires one image input ID, RUNNER, and TARGET'
        readonly input_id=$2
        readonly runner=$3
        readonly target=$4
        [[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] || fail \
            'runner must start with a lowercase letter or digit and contain only lowercase letters, digits, and underscores'
        [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail \
            'target must start with a lowercase letter or digit and contain only lowercase letters, digits, underscores, and hyphens'
        readonly repository="magnet-deploy/runner/$runner/$target"
        ;;
    *) fail 'image role must be provider or runner' ;;
esac

[[ "$input_id" =~ ^sha256:([0-9a-f]{64})$ ]] || fail \
    'image input ID must be sha256 followed by one full lowercase digest'
printf '%s:inputs-%s\n' "$repository" "${BASH_REMATCH[1]}"
